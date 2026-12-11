"""Early-shift battery claim tickets: forecast previews, online policy and simulation.

The morning shift stocks every self-service bay with exactly one battery. Riders
arrive one at a time and only reveal their own power requirement on arrival. The
service decides at the selection entrance whether the first rider receives a firm
ticket (a concrete bay is reserved immediately) or a standby ticket (the bay is
settled jointly when the next rider arrives; if nobody else comes the standby
rider leaves empty handed).

The policy is deliberately built only from information the teller can legitimately
see at each point:

* the immutable bay inventory of the shift (energy, cell spread, plug type);
* the current rider's requirement and the riders already holding tickets;
* a per-shift deterministic random stream for fair symmetric tie-breaking.

Two forecasts that have produced the same arrival prefix therefore lead to
identical decisions. Forecast contents influence only the shift-opening choice of
how often the first rider is asked to wait.
"""
from hashlib import blake2s

from .editions import identifier, integer, switch
from ..codec import encode, payload_hash
from ..errors import ServiceError

MAX_BAYS = 4
MAX_QUEUE = 4
MAX_FORECASTS = 4
SIMULATION_RUNS = 1024
# The first-rider firm probability is chosen from this fixed grid.
GRID_STEPS = 20
DEFAULT_FLOORS = {'favorite_ratio_bp': 8000, 'worst_ratio_bp': 6500, 'firm_first_bp': 6667}


# ---------------------------------------------------------------------------
# Input normalisation and validation
# ---------------------------------------------------------------------------

def bay_record(data):
    return {'key': identifier(data['key'], 'bay'),
            'available_wh': integer(data['available_wh'], 'available_wh', 1, 200000),
            'max_spread_mv': integer(data['max_spread_mv'], 'max_spread_mv', 0, 10000),
            'plug': identifier(data['plug'], 'plug')}


def rider_record(data):
    rider = {'key': identifier(data['key'], 'rider'),
             'min_wh': integer(data['min_wh'], 'min_wh', 1, 200000),
             'max_spread_mv': integer(data['max_spread_mv'], 'max_spread_mv', 0, 10000),
             'plug': identifier(data['plug'], 'plug'),
             'can_wait': switch(data.get('can_wait', False), 'can_wait')}
    return rider


def _floor(value, default, label):
    return integer(value, label, 0, 10000) if value is not None else default


def floors(data):
    return {'favorite_ratio_bp': _floor(data.get('favorite_ratio_bp'), DEFAULT_FLOORS['favorite_ratio_bp'],
                                        'favorite_ratio_bp'),
            'worst_ratio_bp': _floor(data.get('worst_ratio_bp'), DEFAULT_FLOORS['worst_ratio_bp'],
                                     'worst_ratio_bp'),
            'firm_first_bp': _floor(data.get('firm_first_bp'), DEFAULT_FLOORS['firm_first_bp'],
                                    'firm_first_bp')}


def open_request(data):
    shift = identifier(data['shift'], 'shift')
    raw_bays = data['bays']
    if not isinstance(raw_bays, list) or not 1 <= len(raw_bays) <= MAX_BAYS:
        raise ValueError(f'bays must contain 1–{MAX_BAYS} bay objects')
    bays = []
    for item in raw_bays:
        bay = bay_record(item)
        if any(existing['key'] == bay['key'] for existing in bays):
            raise ValueError('bay key is duplicated')
        bays.append(bay)
    raw_forecasts = data['forecasts']
    if not isinstance(raw_forecasts, list) or not 1 <= len(raw_forecasts) <= MAX_FORECASTS:
        raise ValueError(f'forecasts must contain 1–{MAX_FORECASTS} arrival orders')
    forecasts = []
    for position, item in enumerate(raw_forecasts):
        if not isinstance(item, dict):
            raise ValueError('each forecast must be an object')
        riders = item.get('riders')
        if not isinstance(riders, list) or not 1 <= len(riders) <= MAX_QUEUE:
            raise ValueError(f'each forecast needs 1–{MAX_QUEUE} riders')
        queue, seen = [], set()
        for rider_data in riders:
            rider = rider_record(rider_data)
            if rider['key'] in seen:
                raise ValueError('rider key is duplicated within a forecast')
            seen.add(rider['key'])
            queue.append(rider)
        forecast = {'name': identifier(item['name'], 'forecast'), 'riders': queue}
        if any(existing['name'] == forecast['name'] for existing in forecasts):
            raise ValueError('forecast name is duplicated')
        forecasts.append(forecast)
    favorite = identifier(data['favorite'], 'favorite')
    if not any(item['name'] == favorite for item in forecasts):
        raise ValueError('favorite must name one of the forecasts')
    limits = floors(data)
    return {'shift': shift, 'bays': bays, 'forecasts': forecasts,
            'favorite': favorite, 'floors': limits}


# ---------------------------------------------------------------------------
# Deterministic randomness
# ---------------------------------------------------------------------------

def draw_unit(seed, *parts):
    """Return a deterministic uniform value in [0, 1) derived from the shift seed."""
    material = seed + '|' + '|'.join(str(part) for part in parts)
    digest = blake2s(material.encode('utf-8'), digest_size=8).digest()
    return int.from_bytes(digest, 'big') / 2 ** 64


class TicketRng:
    """Deterministic uniform stream shared by the planner simulator and the runtime.

    Both callers construct it from the same seed string, so an identical arrival
    prefix produces identical decisions regardless of whether the shift is being
    simulated at opening or served live.
    """

    def __init__(self, seed):
        self.seed = seed

    def unit(self, *parts):
        return draw_unit(self.seed, *parts)

    def choice(self, options, *parts):
        """Uniform pick among options; a single option needs no random draw."""
        options = tuple(sorted(options))
        if len(options) == 1:
            return options[0]
        return options[int(self.unit(*parts) * len(options))]


# ---------------------------------------------------------------------------
# Compatibility and offline optimum
# ---------------------------------------------------------------------------

def compatible(bay, rider):
    return (bay['available_wh'] >= rider['min_wh']
            and bay['max_spread_mv'] <= rider['max_spread_mv']
            and bay['plug'] == rider['plug'])


def eligible_bays(bays, held, rider):
    return [bay['key'] for bay in bays
            if bay['key'] not in held and compatible(bay, rider)]


def offline_optimum(bays, riders):
    """Maximum bipartite matching of riders to distinct compatible bays."""
    match = {}

    def augment(rider_index, seen):
        rider = riders[rider_index]
        for bay in bays:
            key = bay['key']
            if key in seen or not compatible(bay, rider):
                continue
            seen.add(key)
            if key not in match or augment(match[key], seen):
                match[key] = rider_index
                return True
        return False

    total = 0
    for index in range(len(riders)):
        if augment(index, set()):
            total += 1
    return total


# ---------------------------------------------------------------------------
# Online decision: one pure function shared by the simulator and the runtime
# ---------------------------------------------------------------------------

def _bay(bays, key):
    return next(bay for bay in bays if bay['key'] == key)


def _settle_standby(bays, held, standby_rider, new_rider, rng, ticket_no):
    """Jointly assign bays when a standby holder meets the next arrival."""
    free = [bay['key'] for bay in bays if bay['key'] not in held]
    standby_choices = [key for key in free if compatible(_bay(bays, key), standby_rider)]
    new_choices = [key for key in free if compatible(_bay(bays, key), new_rider)]
    pairs = [(standby_key, new_key) for standby_key in standby_choices
             for new_key in new_choices if standby_key != new_key]
    tag = f'standby:{ticket_no}'
    if pairs:
        standby_key, new_key = rng.choice(pairs, tag, 'pair')
        return standby_key, new_key
    if standby_choices:
        return rng.choice(standby_choices, tag, 'standby-only'), None
    return None, None


def decide_arrival(bays, held, standby_rider, rider, position, can_wait_first,
                   firm_probability, rng, ticket_no):
    """Pure decision for one arrival.

    Returns a dict describing the new ticket (kind/status/bay) plus, when a
    standby ticket is being settled, the standby bay and whether it expired.
    ``held`` is not mutated; the caller applies the returned allocations.
    """
    if standby_rider is not None:
        standby_key, new_key = _settle_standby(bays, held, standby_rider, rider,
                                               rng, ticket_no)
        free = [bay['key'] for bay in bays if bay['key'] not in held]
        eligible = [key for key in free if compatible(_bay(bays, key), rider)]
        return {'kind': 'firm' if new_key is not None else 'none',
                'status': 'reserved' if new_key is not None else 'no_bay',
                'bay': new_key, 'eligible': eligible,
                'standby_bay': standby_key,
                'standby_status': 'reserved' if standby_key is not None else 'expired'}
    choices = eligible_bays(bays, held, rider)
    if not choices:
        return {'kind': 'none', 'status': 'rejected', 'bay': None, 'eligible': []}
    first_waiting = position == 0 and can_wait_first
    if first_waiting:
        goes_firm = rng.unit('first-firm') < firm_probability
        if goes_firm:
            return {'kind': 'firm', 'status': 'reserved',
                    'bay': rng.choice(choices, 'first-firm-bay'), 'eligible': choices}
        return {'kind': 'standby', 'status': 'standby', 'bay': None, 'eligible': choices}
    return {'kind': 'firm', 'status': 'reserved',
            'bay': rng.choice(choices, f'firm:{ticket_no}'), 'eligible': choices}


def simulate_shift(bays, riders, firm_probability, seed):
    """Run one independent shift. Returns (served, first_got_firm) with no I/O."""
    rng = TicketRng(seed)
    held = {}
    standby_index = None
    first_got_firm = None
    served = 0
    for position, rider in enumerate(riders):
        ticket_no = position + 1
        standby_rider = riders[standby_index] if standby_index is not None else None
        decision = decide_arrival(bays, held, standby_rider, rider, position,
                                  rider['can_wait'], firm_probability, rng, ticket_no)
        if standby_index is not None:
            if decision['standby_bay'] is not None:
                held[decision['standby_bay']] = standby_index
                served += 1
            if decision['bay'] is not None:
                held[decision['bay']] = position
                served += 1
            standby_index = None
            continue
        if position == 0:
            first_got_firm = 1 if decision['kind'] == 'firm' else 0
        if decision['kind'] == 'standby':
            standby_index = position
        elif decision['bay'] is not None:
            held[decision['bay']] = position
            served += 1
    return served, first_got_firm


def forecast_stats(bays, forecast, firm_probability, runs=SIMULATION_RUNS):
    riders = forecast['riders']
    optimum = offline_optimum(bays, riders)
    served_total = firm_total = 0
    for run in range(runs):
        seed = f"{forecast['name']}:{run}"
        served, first_firm = simulate_shift(bays, riders, firm_probability, seed)
        served_total += served
        firm_total += int(first_firm == 1)
    average_served = served_total / runs
    firm_rate = firm_total / runs
    return {'name': forecast['name'], 'offline_optimum': optimum,
            'average_served': round(average_served, 6),
            'service_ratio': round(average_served / optimum, 6),
            'firm_first_rate': round(firm_rate, 6)}


def plan_shift(spec, runs=SIMULATION_RUNS):
    """Search the firm-probability grid and pick the Pareto-efficient feasible point."""
    bays, forecasts = spec['bays'], spec['forecasts']
    for forecast in forecasts:
        if offline_optimum(bays, forecast['riders']) < 1:
            raise ServiceError(422, 'unreachable_forecast',
                               f"Forecast {forecast['name']} has no rider with a usable bay")
    evaluations = []
    for step in range(GRID_STEPS + 1):
        probability = step / GRID_STEPS
        stats = [forecast_stats(bays, forecast, probability, runs) for forecast in forecasts]
        by_name = {row['name']: row for row in stats}
        favorite_ratio = by_name[spec['favorite']]['service_ratio']
        worst_ratio = min(row['service_ratio'] for row in stats)
        firm_first = sum(row['firm_first_rate'] for row in stats) / len(stats)
        evaluations.append({'firm_probability': probability, 'stats': stats,
                            'favorite_ratio': favorite_ratio, 'worst_ratio': worst_ratio,
                            'firm_first_rate': round(firm_first, 6)})
    floors = spec['floors']
    feasible = [row for row in evaluations
                if row['favorite_ratio'] * 10000 >= floors['favorite_ratio_bp']
                and row['worst_ratio'] * 10000 >= floors['worst_ratio_bp']
                and row['firm_first_rate'] * 10000 >= floors['firm_first_bp']]
    if not feasible:
        return {'accepted': False, 'evaluations': evaluations, 'selection': None}
    metrics = ('favorite_ratio', 'worst_ratio', 'firm_first_rate')

    def dominates(left, right):
        # True when left is no worse on every metric and strictly better on one:
        # such a plan would make the station master reject ``right``.
        no_worse = all(left[name] >= right[name] for name in metrics)
        strictly_better = any(left[name] > right[name] for name in metrics)
        return no_worse and strictly_better

    frontier = [candidate for candidate in feasible
                if not any(dominates(other, candidate) for other in feasible)]
    # On the Pareto frontier maximise the worst-case ratio, then the favourite,
    # then the firm-first rate, then the lowest probability (least waiting imposed).
    selection = max(frontier, key=lambda row: (
        row['worst_ratio'], row['favorite_ratio'], row['firm_first_rate'],
        -row['firm_probability']))
    return {'accepted': True, 'evaluations': evaluations, 'selection': selection,
            'pareto_frontier': [row['firm_probability'] for row in frontier]}


def plan_fingerprint(spec):
    return payload_hash(spec)
