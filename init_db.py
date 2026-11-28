import sqlite3, random
from datetime import date, timedelta

DB = "camp.db"
FIRST = [
    "Wanjiru",
    "Otieno",
    "Achieng",
    "Kamau",
    "Mwangi",
    "Akinyi",
    "Odhiambo",
    "Njeri",
    "Kipchoge",
    "Atieno",
]
LAST = ["Mutua", "Kimani", "Ouma", "Njoroge", "Chebet", "Maina", "Omondi", "Wambui"]
CAMPS = ["Diabetes", "Blood Pressure"]

# Table definitions are shared with app.py so both always agree.
REFERRALS_DDL = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    camp TEXT NOT NULL,
    camp_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting'
        CHECK (status IN ('waiting','booked','called','voided')),
    appointment_date TEXT,
    updated_at TEXT
);
"""

HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referral_id INTEGER NOT NULL REFERENCES referrals(id),
    action TEXT NOT NULL CHECK (action IN ('booked','called','undo','void')),
    old_status TEXT,
    new_status TEXT,
    old_appointment_date TEXT,
    new_appointment_date TEXT,
    note TEXT,
    changed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_referral ON history (referral_id, id);
"""


def main():
    random.seed(7)
    con = sqlite3.connect(DB)
    con.executescript("DROP TABLE IF EXISTS history; DROP TABLE IF EXISTS referrals;")
    con.executescript(REFERRALS_DDL.format(name="referrals"))
    con.executescript(HISTORY_DDL)
    today = date.today()
    rows = []
    for _ in range(50):
        name = f"{random.choice(FIRST)} {random.choice(LAST)}"
        phone = "+2547" + "".join(random.choices("0123456789", k=8))
        camp = random.choice(CAMPS)
        camp_date = today - timedelta(days=random.randint(1, 40))
        status = random.choices(["waiting", "booked", "called"], weights=[5, 3, 2])[0]
        appt = None
        if status != "waiting":
            appt = (camp_date + timedelta(days=random.randint(7, 21))).isoformat()
        rows.append(
            (name, phone, camp, camp_date.isoformat(), status, appt, today.isoformat())
        )
    con.executemany(
        "INSERT INTO referrals (name, phone, camp, camp_date, status, appointment_date, updated_at) VALUES (?,?,?,?,?,?,?)",
        rows,
    )
    con.commit()
    con.close()
    print(f"Seeded {len(rows)} fake referrals into {DB}")


if __name__ == "__main__":
    main()
