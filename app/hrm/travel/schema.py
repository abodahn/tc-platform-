"""HR lane I — travel tables (additive). Money is Decimal TEXT; trip dates are Cairo days.

  hrm_trv_profiles  one traveller profile per employee: passport (number encrypted, see
                    app/hrm/core/pii.py), expiry (sensitive: masked unless hrm_sensitive_view
                    or the traveller), preferences, emergency contact.
  hrm_trv_requests  a trip: purpose, destination, dates, estimated cost, advance asked;
                    workflow trv_travel (manager -> HR -> booking). advance_id links the
                    payroll advance (hrm_advances); expense_ref is a soft link to an expense
                    claim (a reference string, no foreign key).
  hrm_trv_legs      the itinerary: flights, trains, hotels... (leg_date/leg_time = local trip time).
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_trv_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    passport_enc TEXT, passport_country TEXT, passport_expiry TEXT,
    seat_pref TEXT, meal_pref TEXT,
    emergency_name TEXT, emergency_phone TEXT, notes TEXT,
    expiry_warned TEXT,                    -- the expiry date the last warning was rung for
    updated_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_trv_prof_emp ON hrm_trv_profiles(employee_id);

CREATE TABLE IF NOT EXISTS hrm_trv_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, employee_id INTEGER NOT NULL,
    purpose TEXT NOT NULL, trip_type TEXT DEFAULT 'domestic',   -- domestic / international
    destination TEXT NOT NULL, country TEXT,
    depart_date TEXT NOT NULL, return_date TEXT NOT NULL,
    transport TEXT, needs_hotel INTEGER DEFAULT 0,
    est_cost TEXT, advance_amount TEXT, currency TEXT DEFAULT 'EGP',
    status TEXT DEFAULT 'in_approval',     -- in_approval / booked / rejected / cancelled
    wf_instance_id INTEGER, advance_id INTEGER, expense_ref TEXT,
    requested_by INTEGER, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_trv_req_emp ON hrm_trv_requests(employee_id, depart_date);
CREATE INDEX IF NOT EXISTS ix_hrm_trv_req_status ON hrm_trv_requests(status);

CREATE TABLE IF NOT EXISTS hrm_trv_legs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                    -- flight / train / bus / car / hotel / other
    from_place TEXT, to_place TEXT, leg_date TEXT, leg_time TEXT,
    carrier TEXT, booking_ref TEXT, cost TEXT, note TEXT,
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_trv_legs_req ON hrm_trv_legs(request_id);
"""


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    # the trip page used to post the word None back as the claim reference
    conn.execute("UPDATE hrm_trv_requests SET expense_ref=NULL WHERE expense_ref='None'")
    conn.commit()
