"""A small pretend company for the Travel Desk tests: Prime's people list in its real shape (a chain from an executive director down to
executives, one person who has left, one with no official email), plus a desk member and a chief of staff."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from traveldesk import db as D
from traveldesk.hr import Directory
from traveldesk.service import Service


def person(i, name, grade, rm, mobile, dept="Sales", desig="Manager", left=False, email=True):
    return {"id": i, "name": name, "email": f"{name.split()[0].lower()}@axestrack.com" if email else "", "empid": f"E{i:03d}",
            "mobileno": mobile, "department_name": dept, "designation": desig, "grade": grade, "_reporting_user_id": rm,
            "work_location": "Jaipur", "employeestatus": "Confirmed", "_doj": "2020-01-01", "_dol": "2026-10-01" if left else None}


ROWS = [
    person(1, "Priya Rao", "T-2", None, "9000000001", desig="Executive Director"),
    person(2, "Vikram Shah", "D-2B", 1, "9000000002", desig="Director"),
    person(3, "Anil Gupta", "S-3A", 2, "9000000003", desig="GM"),
    person(4, "Neha Joshi", "M-2B", 3, "9000000004"),
    person(5, "Amit Sharma", "E-2B", 4, "9000000005", desig="Sr. Executive"),
    person(6, "Rohit Verma", "E-1B", 4, "9000000006", desig="Executive"),
    person(7, "Sana Khan", "E-2A", 4, "9000000007", desig="Travel Desk Executive"),
    person(8, "Old Boss", "S-3A", 2, "9000000008", left=True),
    person(9, "Dev Patel", "E-1B", 8, "9000000009"),
    person(10, "Meera Iyer", "D-1B", 1, "9000000010", desig="Chief of Staff"),
    person(11, "Karan Mehta", "E-1B", 4, "9000000011", email=False),
    person(12, "Tara Nair", "S-1A", 3, "9000000012", desig="AGM"),
    person(13, "Zoya Ali", "E-1B", 12, "9000000013", desig="Executive"),
]


_PG = []


def make(staff=True):
    """A fresh service. With TD_TEST_PG (a Postgres DSN) and TD_SCHEMA=travel_test the same tests run on Postgres, through ONE
    connection that is emptied each time (the shared login has a connection budget)."""
    if os.environ.get("TD_TEST_PG"):
        if not _PG:
            _PG.append(D.Db(os.environ["TD_TEST_PG"]))
        store = _PG[0]
        store.reset()
    else:
        store = D.Db("sqlite://:memory:")
        store.init()
    s = Service(store, Directory(store, "", fetch=lambda: ROWS))
    s.hr.refresh(force=True)
    if staff:
        s.add_staff("desk", phone="9000000007")
        s.add_staff("cos", phone="9000000010")
    return s


def ph(n):
    return f"91900000{n:04d}"


AMIT, ROHIT, NEHA, ANIL, SANA, VIKRAM, MEERA, DEV, KARAN, ZOYA = ph(5), ph(6), ph(4), ph(3), ph(7), ph(2), ph(10), ph(9), ph(11), ph(13)
