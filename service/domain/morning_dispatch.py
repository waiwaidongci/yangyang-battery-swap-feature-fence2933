"""Persist early-shift ticket plans and run the online ticket state machine."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import morning
from .editions import identifier, integer


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS morning_shift(
        shift TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, accepted INTEGER NOT NULL,
        firm_probability REAL NOT NULL, favorite TEXT NOT NULL,
        bays TEXT NOT NULL, forecasts TEXT NOT NULL, floors TEXT NOT NULL,
        plan TEXT NOT NULL, opened_at INTEGER NOT NULL, closed INTEGER NOT NULL DEFAULT 0
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS morning_ticket(
        shift TEXT NOT NULL, ticket_no INTEGER NOT NULL, rider TEXT NOT NULL,
        kind TEXT NOT NULL, status TEXT NOT NULL, bay TEXT,
        request_hash TEXT NOT NULL, detail TEXT NOT NULL,
        PRIMARY KEY(shift, ticket_no),
        FOREIGN KEY(shift) REFERENCES morning_shift(shift)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS morning_ticket_receipt(
        shift TEXT NOT NULL, receipt TEXT PRIMARY KEY, ticket_no INTEGER NOT NULL,
        request_hash TEXT NOT NULL, result TEXT NOT NULL,
        FOREIGN KEY(shift) REFERENCES morning_shift(shift)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS morning_collection(
        shift TEXT NOT NULL, ticket_no INTEGER NOT NULL, bay TEXT NOT NULL,
        at INTEGER NOT NULL, request_hash TEXT NOT NULL,
        PRIMARY KEY(shift, ticket_no),
        FOREIGN KEY(shift, ticket_no) REFERENCES morning_ticket(shift, ticket_no)
    )''')


def _load_shift(db, shift):
    row = db.execute('SELECT * FROM morning_shift WHERE shift=?', (shift,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_shift', 'Open the morning shift before issuing tickets')
    return row


def open_shift(db, data):
    spec = morning.open_request(data)
    at = integer(data['at'], 'at')
    fingerprint = morning.plan_fingerprint(spec)
    previous = db.execute('SELECT fingerprint, accepted FROM morning_shift WHERE shift=?',
                          (spec['shift'],)).fetchone()
    if previous is not None and previous['fingerprint'] != fingerprint:
        raise ServiceError(409, 'shift_plan_changed',
                           'Reopen a revised shift plan under a new shift identifier')
    if previous is not None:
        row = _load_shift(db, spec['shift'])
        return {'shift': spec['shift'], 'accepted': bool(row['accepted']), 'reused': True,
                'plan': json.loads(row['plan'])}
    plan = morning.plan_shift(spec)
    selection = plan['selection']
    db.execute('''INSERT INTO morning_shift(shift,fingerprint,accepted,firm_probability,favorite,
        bays,forecasts,floors,plan,opened_at,closed) VALUES(?,?,?,?,?,?,?,?,?,?,0)''',
               (spec['shift'], fingerprint, int(plan['accepted']),
                selection['firm_probability'] if selection else 0.0, spec['favorite'],
                encode(spec['bays']), encode(spec['forecasts']), encode(spec['floors']),
                encode(plan), at))
    return {'shift': spec['shift'], 'accepted': plan['accepted'], 'reused': False,
            'firm_probability': selection['firm_probability'] if selection else None,
            'plan': plan}


def _next_ticket_no(db, shift):
    row = db.execute('SELECT coalesce(max(ticket_no),0)+1 AS next FROM morning_ticket WHERE shift=?',
                     (shift,)).fetchone()
    return row['next']


def _arrival_position(db, shift):
    """Zero-based arrival index, matching the planner simulator position.

    Every arrival consumes one ticket number, including arrivals that settle a
    standby ticket without creating a new ticket of their own, so the highest
    issued number (not the row count) gives the next arrival position.
    """
    row = db.execute('SELECT coalesce(max(ticket_no),0) AS n FROM morning_ticket WHERE shift=?',
                     (shift,)).fetchone()
    return row['n']


def _active_standby(db, shift):
    return db.execute('''SELECT * FROM morning_ticket WHERE shift=? AND status='standby'
        ORDER BY ticket_no LIMIT 1''', (shift,)).fetchone()


def _held_bays(db, shift):
    # Bays are held once a ticket reserves them and stay held through collection.
    # A standby ticket has no bay yet; an expired or rejected ticket holds nothing.
    return {row['bay'] for row in db.execute(
        "SELECT bay FROM morning_ticket WHERE shift=? AND status IN ('reserved','collected')",
        (shift,))}


def _persist_ticket(db, shift, ticket_no, rider, kind, status, bay, request, detail):
    db.execute('''INSERT INTO morning_ticket(shift,ticket_no,rider,kind,status,bay,request_hash,detail)
        VALUES(?,?,?,?,?,?,?,?)''',
               (shift, ticket_no, rider, kind, status, bay, payload_hash(request), encode(detail)))


def _receipt(db, shift, receipt, ticket_no, request, result):
    db.execute('''INSERT INTO morning_ticket_receipt(shift,receipt,ticket_no,request_hash,result)
        VALUES(?,?,?,?,?)''', (shift, receipt, ticket_no, payload_hash(request), encode(result)))


def _reuse_receipt(db, shift, receipt, request):
    row = db.execute('SELECT * FROM morning_ticket_receipt WHERE shift=? AND receipt=?',
                     (shift, receipt)).fetchone()
    if row is None:
        return None
    if row['request_hash'] != payload_hash(request):
        raise ServiceError(409, 'receipt_collision', 'Receipt identifier was already used')
    return json.loads(row['result'])


def issue_ticket(db, data):
    shift = identifier(data['shift'], 'shift')
    receipt = identifier(data['receipt'], 'receipt')
    rider = morning.rider_record(data['rider'])
    row = _load_shift(db, shift)
    if not row['accepted']:
        raise ServiceError(409, 'shift_not_accepted', 'The shift plan was rejected; no tickets are issued')
    if row['closed']:
        raise ServiceError(409, 'shift_closed', 'The shift is closed and no longer issues tickets')
    request = {'shift': shift, 'receipt': receipt, 'rider': rider}
    cached = _reuse_receipt(db, shift, receipt, request)
    if cached is not None:
        return {**cached, 'reused': True}
    bays = json.loads(row['bays'])
    firm_probability = row['firm_probability']
    ticket_no = _next_ticket_no(db, shift)
    position = _arrival_position(db, shift)
    standby = _active_standby(db, shift)
    held = _held_bays(db, shift)
    rng = morning.TicketRng(f"{shift}:{row['fingerprint']}")
    standby_rider = json.loads(standby['detail'])['rider'] if standby is not None else None
    # RNG draw tags follow the arrival position, exactly as in morning.simulate_shift.
    decision = morning.decide_arrival(bays, held, standby_rider, rider, position,
                                      rider['can_wait'], firm_probability, rng, position + 1)

    if standby is not None:
        if decision['standby_bay'] is not None:
            db.execute("UPDATE morning_ticket SET status='reserved', bay=? WHERE shift=? AND ticket_no=?",
                       (decision['standby_bay'], shift, standby['ticket_no']))
        else:
            db.execute("UPDATE morning_ticket SET status='expired', bay=NULL WHERE shift=? AND ticket_no=?",
                       (shift, standby['ticket_no']))
        if decision['bay'] is not None:
            _persist_ticket(db, shift, ticket_no, rider['key'], 'firm', 'reserved',
                            decision['bay'], request,
                            {'rider': rider, 'settled_with': standby['ticket_no'],
                             'eligible': decision['eligible']})
            new_ticket = ticket_no
        else:
            # The newcomer gets no bay, but the arrival still consumes a ticket number
            # so arrival positions stay aligned with the planner simulator.
            _persist_ticket(db, shift, ticket_no, rider['key'], 'none', 'no_bay', None, request,
                            {'rider': rider, 'settled_with': standby['ticket_no'],
                             'eligible': decision['eligible']})
            new_ticket = None
        result = {'shift': shift, 'receipt': receipt, 'ticket_no': new_ticket,
                  'kind': decision['kind'], 'status': decision['status'],
                  'bay': decision['bay'], 'standby_ticket': standby['ticket_no'],
                  'standby_bay': decision['standby_bay'],
                  'standby_status': decision['standby_status']}
        _receipt(db, shift, receipt, new_ticket or standby['ticket_no'], request, result)
        return {**result, 'reused': False}

    detail = {'rider': rider, 'eligible': decision['eligible']}
    _persist_ticket(db, shift, ticket_no, rider['key'], decision['kind'],
                    decision['status'], decision['bay'], request, detail)
    result = {'shift': shift, 'receipt': receipt, 'ticket_no': ticket_no,
              'kind': decision['kind'], 'status': decision['status'],
              'bay': decision['bay'],
              'eligible_bays': decision['eligible'] if decision['kind'] == 'standby' else None}
    _receipt(db, shift, receipt, ticket_no, request, result)
    return {**result, 'reused': False}


def collect_battery(db, data):
    shift = identifier(data['shift'], 'shift')
    ticket_no = integer(data['ticket_no'], 'ticket_no', 1)
    at = integer(data['at'], 'at')
    request = {'shift': shift, 'ticket_no': ticket_no, 'at': at}
    row = _load_shift(db, shift)
    ticket = db.execute('SELECT * FROM morning_ticket WHERE shift=? AND ticket_no=?',
                        (shift, ticket_no)).fetchone()
    if ticket is None:
        raise ServiceError(404, 'unknown_ticket', 'The ticket number does not exist for this shift')
    previous = db.execute('SELECT * FROM morning_collection WHERE shift=? AND ticket_no=?',
                          (shift, ticket_no)).fetchone()
    if previous is not None:
        # An identical collection request is a safe retry even after the ticket flipped
        # to collected; a changed request against the same ticket is a conflict.
        if previous['request_hash'] != payload_hash(request):
            raise ServiceError(409, 'collection_collision', 'Collection was already recorded')
        return {'shift': shift, 'ticket_no': ticket_no, 'bay': previous['bay'],
                'at': previous['at'], 'reused': True}
    if ticket['status'] not in ('firm', 'reserved'):
        raise ServiceError(409, 'ticket_not_collectable',
                           f"Ticket is {ticket['status']} and cannot collect a battery")
    db.execute('INSERT INTO morning_collection VALUES(?,?,?,?,?)',
               (shift, ticket_no, ticket['bay'], at, payload_hash(request)))
    db.execute("UPDATE morning_ticket SET status='collected' WHERE shift=? AND ticket_no=?",
               (shift, ticket_no))
    return {'shift': shift, 'ticket_no': ticket_no, 'bay': ticket['bay'], 'at': at,
            'reused': False}


def read_ticket(db, data):
    shift = identifier(data['shift'], 'shift')
    ticket_no = integer(data['ticket_no'], 'ticket_no', 1)
    _load_shift(db, shift)
    ticket = db.execute('SELECT * FROM morning_ticket WHERE shift=? AND ticket_no=?',
                        (shift, ticket_no)).fetchone()
    if ticket is None:
        raise ServiceError(404, 'unknown_ticket', 'The ticket number does not exist for this shift')
    collection = db.execute('SELECT at FROM morning_collection WHERE shift=? AND ticket_no=?',
                            (shift, ticket_no)).fetchone()
    detail = json.loads(ticket['detail'])
    # A rider waited one number only when their own ticket started as a standby.
    waited_one = ticket['kind'] == 'standby'
    return {'shift': shift, 'ticket_no': ticket_no, 'rider': ticket['rider'],
            'kind': ticket['kind'], 'status': ticket['status'], 'bay': ticket['bay'],
            'waited_one_number': waited_one,
            'collected_at': collection['at'] if collection else None,
            'eligible_bays_at_issue': detail.get('eligible')}


def close_shift(db, data):
    shift = identifier(data['shift'], 'shift')
    row = _load_shift(db, shift)
    if row['closed']:
        return {'shift': shift, 'closed': True, 'reused': True}
    db.execute("UPDATE morning_shift SET closed=1 WHERE shift=?", (shift,))
    pending = db.execute("SELECT ticket_no FROM morning_ticket WHERE shift=? AND status='standby'",
                         (shift,)).fetchall()
    for item in pending:
        db.execute("UPDATE morning_ticket SET status='expired', bay=NULL WHERE shift=? AND ticket_no=?",
                   (shift, item['ticket_no']))
    return {'shift': shift, 'closed': True, 'expired_standby': [item['ticket_no'] for item in pending],
            'reused': False}
