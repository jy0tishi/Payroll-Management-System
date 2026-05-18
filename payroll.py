import csv
import getpass
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timedelta

DATA_FILE = "payroll_data.json"
BACKUP_FILE = "payroll_data_backup.json"
CONFIG_FILE = "payroll_config.json"
AUDIT_LOG_FILE = "audit_log.jsonl"
ARCHIVE_DIR = "archives"

MAX_NAME_LENGTH = 40
MAX_SALARY = 1_000_000.0
MAX_STIPEND = 200_000.0
MAX_HOURLY_RATE = 10_000.0
MAX_HOURS_WORKED = 300.0
MAX_DECIMALS = 2
MAX_LOGIN_ATTEMPTS = 3
LOCKOUT_SECONDS = 30
SESSION_TIMEOUT_MINUTES = 10
PAGE_SIZE = 10


class Employee:
    def __init__(self, emp_id, name, created_at=None):
        self.emp_id = emp_id
        self.name = name
        self.created_at = created_at or now_ts()
        self.updated_at = self.created_at
        self._salary = 0.0

    def calculate_salary(self):
        return self._salary

    def get_type(self):
        return "Employee"

    def to_dict(self):
        return {
            "type": self.get_type(),
            "emp_id": self.emp_id,
            "name": self.name,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class FullTimeEmployee(Employee):
    def __init__(self, emp_id, name, monthly_salary, created_at=None):
        super().__init__(emp_id, name, created_at)
        self.monthly_salary = monthly_salary

    @property
    def monthly_salary(self):
        return self._salary

    @monthly_salary.setter
    def monthly_salary(self, value):
        self._salary = float(value)

    def calculate_salary(self):
        return self.monthly_salary

    def get_type(self):
        return "Full Time"

    def to_dict(self):
        data = super().to_dict()
        data["monthly_salary"] = self.monthly_salary
        return data


class Intern(Employee):
    def __init__(self, emp_id, name, stipend, created_at=None):
        super().__init__(emp_id, name, created_at)
        self.stipend = stipend

    @property
    def stipend(self):
        return self._salary

    @stipend.setter
    def stipend(self, value):
        self._salary = float(value)

    def calculate_salary(self):
        return self.stipend

    def get_type(self):
        return "Intern"

    def to_dict(self):
        data = super().to_dict()
        data["stipend"] = self.stipend
        return data


class Contractor(Employee):
    def __init__(self, emp_id, name, hourly_rate, hours_worked, created_at=None):
        super().__init__(emp_id, name, created_at)
        self.hourly_rate = hourly_rate
        self.hours_worked = hours_worked

    def calculate_salary(self):
        return self.hourly_rate * self.hours_worked

    def get_type(self):
        return "Contractor"

    def to_dict(self):
        data = super().to_dict()
        data["hourly_rate"] = self.hourly_rate
        data["hours_worked"] = self.hours_worked
        return data


employees = []
deleted_employees = []
used_emp_ids = set()
next_emp_number = 1
event_log = []
undo_stack = []
admin_session = {"authenticated_at": None}
auth_state = {"failed_attempts": 0, "locked_until": None}
config = {}


def now_ts():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_archive_dir():
    if not os.path.exists(ARCHIVE_DIR):
        os.makedirs(ARCHIVE_DIR, exist_ok=True)


def log_event(action, emp_id, details):
    entry = {"timestamp": now_ts(), "action": action, "emp_id": emp_id, "details": details}
    event_log.append(entry)
    # Immediate append-to-disk audit log so crash does not lose recent events.
    with open(AUDIT_LOG_FILE, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def hash_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_data_payload(payload):
    canonical = json.dumps(payload, sort_keys=True)
    return hash_text(canonical)


def get_data_snapshot():
    return {
        "employees": [emp.to_dict() for emp in employees],
        "deleted_employees": [emp.to_dict() for emp in deleted_employees],
        "used_emp_ids": sorted(list(used_emp_ids)),
        "next_emp_number": next_emp_number,
        "event_log": event_log[-2000:],
    }


def build_employee(record):
    emp_type = record.get("type")
    if emp_type == "Full Time":
        emp = FullTimeEmployee(
            record["emp_id"],
            record["name"],
            record["monthly_salary"],
            record.get("created_at"),
        )
    elif emp_type == "Intern":
        emp = Intern(
            record["emp_id"],
            record["name"],
            record["stipend"],
            record.get("created_at"),
        )
    elif emp_type == "Contractor":
        emp = Contractor(
            record["emp_id"],
            record["name"],
            record["hourly_rate"],
            record["hours_worked"],
            record.get("created_at"),
        )
    else:
        return None
    emp.updated_at = record.get("updated_at", emp.created_at)
    return emp


def save_data():
    payload = get_data_snapshot()
    payload["integrity_hash"] = hash_data_payload(payload)
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as source:
            content = source.read()
        with open(BACKUP_FILE, "w", encoding="utf-8") as backup:
            backup.write(content)
        ensure_archive_dir()
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        with open(os.path.join(ARCHIVE_DIR, f"backup_{timestamp}.json"), "w", encoding="utf-8") as archived:
            archived.write(content)
    with open(DATA_FILE, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def load_data():
    global next_emp_number
    payload = load_best_payload()
    if payload is None:
        return

    for record in payload.get("employees", []):
        emp = build_employee(record)
        if emp:
            employees.append(emp)

    for record in payload.get("deleted_employees", []):
        emp = build_employee(record)
        if emp:
            deleted_employees.append(emp)

    used_emp_ids.update(payload.get("used_emp_ids", []))
    next_emp_number = max(1, int(payload.get("next_emp_number", 1)))
    event_log.extend(payload.get("event_log", []))


def payload_is_valid(payload):
    integrity_hash = payload.get("integrity_hash")
    if not integrity_hash:
        return False
    check = dict(payload)
    check.pop("integrity_hash", None)
    return hash_data_payload(check) == integrity_hash


def try_load_payload(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return None
    if payload_is_valid(payload):
        payload.pop("integrity_hash", None)
        return payload
    return None


def load_best_payload():
    candidates = []
    if os.path.exists(DATA_FILE):
        candidates.append(DATA_FILE)
    if os.path.exists(BACKUP_FILE):
        candidates.append(BACKUP_FILE)
    if os.path.exists(ARCHIVE_DIR):
        archived = sorted(
            [os.path.join(ARCHIVE_DIR, f) for f in os.listdir(ARCHIVE_DIR) if f.endswith(".json")],
            reverse=True,
        )
        candidates.extend(archived[:20])

    for candidate in candidates:
        payload = try_load_payload(candidate)
        if payload is not None:
            if candidate != DATA_FILE:
                print(f"Recovered data from: {candidate}")
            return payload
    print("No valid data file found. Starting with fresh data.")
    return None


def format_money(value):
    return f"{value:,.2f}"


def normalize_spaces(text):
    return " ".join(text.strip().split())


def get_non_empty_choice(prompt):
    while True:
        value = input(prompt).strip()
        if value:
            return value
        print("Input cannot be empty.")


def get_valid_name(prompt, current_name=None):
    while True:
        value = normalize_spaces(input(prompt))
        if not value:
            print("Name cannot be blank.")
            continue
        if len(value) > MAX_NAME_LENGTH:
            print(f"Name too long. Max length is {MAX_NAME_LENGTH} characters.")
            continue
        if not re.fullmatch(r"[A-Za-z][A-Za-z .'\-]*", value):
            print("Name can contain letters, spaces, dots, hyphens, apostrophes.")
            continue
        if current_name is None or value.lower() != current_name.lower():
            similar = [emp for emp in employees if normalize_spaces(emp.name).lower() == value.lower()]
            if similar:
                print("Warning: same name exists. Continue carefully using employee IDs.")
        return value


def get_numeric_input(prompt, minimum, maximum, decimals=None):
    while True:
        raw = input(prompt).strip()
        if not raw:
            print("Input cannot be empty.")
            continue
        try:
            value = float(raw)
        except ValueError:
            print("Invalid input! Please enter numbers only.")
            continue
        if value < minimum:
            print(f"Value cannot be less than {minimum}.")
            continue
        if value > maximum:
            print(f"Value cannot be greater than {maximum}.")
            continue
        if decimals is not None:
            token = raw.split(".")
            if len(token) == 2 and len(token[1]) > decimals:
                print(f"Value can have at most {decimals} decimal places.")
                continue
        return value


def generate_emp_id():
    global next_emp_number
    while True:
        emp_id = f"EMP{next_emp_number:03d}"
        next_emp_number += 1
        if emp_id not in used_emp_ids:
            used_emp_ids.add(emp_id)
            return emp_id


def find_employee_by_id(emp_id):
    lookup_id = emp_id.strip().lower()
    for emp in employees:
        if emp.emp_id.lower() == lookup_id:
            return emp
    return None


def find_deleted_employee_by_id(emp_id):
    lookup_id = emp_id.strip().lower()
    for emp in deleted_employees:
        if emp.emp_id.lower() == lookup_id:
            return emp
    return None


def display_all_employees_brief():
    print("\n===== All Active Employees =====")
    if not employees:
        print("No employees available.")
        return
    display_paginated_records(employees)


def display_paginated_records(employee_list):
    if not employee_list:
        print("No employees available.")
        return
    total_pages = (len(employee_list) + PAGE_SIZE - 1) // PAGE_SIZE
    page = 1
    while True:
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        page_records = employee_list[start:end]
        print(f"\nPage {page}/{total_pages}")
        for index, emp in enumerate(page_records, start=start + 1):
            print(f"{index}. {emp.emp_id} | {emp.name} | {emp.get_type()}")
        if total_pages == 1:
            return
        nav = get_non_empty_choice("n=next, p=prev, q=quit: ").lower()
        if nav == "n" and page < total_pages:
            page += 1
        elif nav == "p" and page > 1:
            page -= 1
        elif nav == "q":
            return
        else:
            print("Invalid navigation input.")


def display_employee_records(employee_list, show_summary=True):
    print("\n===== Payroll Details =====")
    if not employee_list:
        print("No employees found.")
        return

    total_payroll = 0.0
    counts = {"Full Time": 0, "Intern": 0, "Contractor": 0}
    for emp in employee_list:
        salary = emp.calculate_salary()
        counts[emp.get_type()] = counts.get(emp.get_type(), 0) + 1
        total_payroll += salary
        print(
            f"{emp.emp_id:<8} | {emp.name:<40} | {emp.get_type():<10} | Salary: {format_money(salary)}"
        )

    if show_summary:
        print("\n===== Summary =====")
        print(f"Full Time: {counts['Full Time']}")
        print(f"Interns: {counts['Intern']}")
        print(f"Contractors: {counts['Contractor']}")
        print(f"Total Employees: {len(employee_list)}")
        print(f"Total Payroll: {format_money(total_payroll)}")


def filtered_employees_menu():
    print("\nDisplay Payroll For:")
    print("1. Full Time Employees")
    print("2. Interns")
    print("3. Contractors")
    print("4. All Employees")
    payroll_choice = get_non_empty_choice("Enter your choice: ")

    if payroll_choice == "1":
        return [emp for emp in employees if isinstance(emp, FullTimeEmployee)]
    if payroll_choice == "2":
        return [emp for emp in employees if isinstance(emp, Intern)]
    if payroll_choice == "3":
        return [emp for emp in employees if isinstance(emp, Contractor)]
    if payroll_choice == "4":
        return list(employees)
    print("Invalid payroll filter choice! Please try again.")
    return None


def display_payroll():
    selected = filtered_employees_menu()
    if selected is None:
        return
    if not selected:
        print("No employees found for the selected category.")
        return

    print("\nSort by Salary:")
    print("1. No Sorting")
    print("2. Ascending")
    print("3. Descending")
    sort_choice = get_non_empty_choice("Enter your choice: ")
    if sort_choice == "2":
        selected.sort(key=lambda emp: emp.calculate_salary())
    elif sort_choice == "3":
        selected.sort(key=lambda emp: emp.calculate_salary(), reverse=True)
    elif sort_choice != "1":
        print("Invalid sort choice. Showing unsorted data.")

    display_employee_records(selected)


def add_employee():
    print("\nEmployee Type:")
    print("1. Full Time")
    print("2. Intern")
    print("3. Contractor")
    emp_type = get_non_empty_choice("Enter your choice: ")
    if emp_type not in {"1", "2", "3"}:
        print("Invalid employee type.")
        return

    emp_id = generate_emp_id()
    print(f"Generated Employee ID: {emp_id}")
    name = get_valid_name("Enter Name: ")

    if emp_type == "1":
        monthly_salary = get_numeric_input("Enter Monthly Salary: ", 0, MAX_SALARY)
        emp = FullTimeEmployee(emp_id, name, monthly_salary)
    elif emp_type == "2":
        stipend = get_numeric_input("Enter Stipend: ", 0, MAX_STIPEND)
        emp = Intern(emp_id, name, stipend)
    else:
        hourly_rate = get_numeric_input("Enter Hourly Rate: ", 0, MAX_HOURLY_RATE)
        hours_worked = get_numeric_input(
            "Enter Hours Worked: ", 0, MAX_HOURS_WORKED, decimals=MAX_DECIMALS
        )
        emp = Contractor(emp_id, name, hourly_rate, hours_worked)

    employees.append(emp)
    undo_stack.append({"action": "ADD", "employee_id": emp.emp_id})
    log_event("ADD", emp.emp_id, f"Added {emp.get_type()} employee")
    save_data()
    print("Employee added successfully!")


def update_employee_details():
    display_all_employees_brief()
    if not employees:
        return

    emp_id = get_non_empty_choice("Enter Employee ID to update: ")
    emp = find_employee_by_id(emp_id)
    if not emp:
        print("Employee not found!")
        return

    print("\nUpdate Options:")
    print("1. Name")
    print("2. Compensation")
    print("3. Employee ID")
    update_choice = get_non_empty_choice("Enter your choice: ")

    if update_choice == "1":
        before = emp.to_dict()
        old_name = emp.name
        emp.name = get_valid_name("Enter New Name: ", current_name=emp.name)
        emp.updated_at = now_ts()
        log_event("UPDATE", emp.emp_id, f"Name: {old_name} -> {emp.name}")
        undo_stack.append({"action": "UPDATE", "before": before, "after": emp.to_dict()})
        save_data()
        print("Employee name updated successfully!")
    elif update_choice == "2":
        before = emp.to_dict()
        if isinstance(emp, FullTimeEmployee):
            emp.monthly_salary = get_numeric_input(
                "Enter New Monthly Salary: ", 0, MAX_SALARY
            )
        elif isinstance(emp, Intern):
            emp.stipend = get_numeric_input("Enter New Stipend: ", 0, MAX_STIPEND)
        else:
            emp.hourly_rate = get_numeric_input(
                "Enter New Hourly Rate: ", 0, MAX_HOURLY_RATE
            )
            emp.hours_worked = get_numeric_input(
                "Enter New Hours Worked: ", 0, MAX_HOURS_WORKED, decimals=MAX_DECIMALS
            )
        emp.updated_at = now_ts()
        log_event("UPDATE", emp.emp_id, "Compensation updated")
        undo_stack.append({"action": "UPDATE", "before": before, "after": emp.to_dict()})
        save_data()
        print("Employee compensation updated successfully!")
    elif update_choice == "3":
        print("Employee ID editing is disabled to protect history integrity.")
    else:
        print("Invalid update option.")


def delete_employee():
    display_all_employees_brief()
    if not employees:
        return

    emp_id = get_non_empty_choice("Enter Employee ID to delete: ")
    emp = find_employee_by_id(emp_id)
    if not emp:
        print("Employee not found!")
        return

    confirm = get_non_empty_choice(
        f"Confirm delete for {emp.emp_id} ({emp.name})? Type YES/Y to continue: "
    ).lower()
    if confirm not in {"yes", "y"}:
        print("Deletion cancelled.")
        return

    employees.remove(emp)
    emp.updated_at = now_ts()
    deleted_employees.append(emp)
    undo_stack.append({"action": "DELETE", "employee": emp.to_dict()})
    log_event("DELETE", emp.emp_id, f"Deleted {emp.get_type()} employee")
    save_data()
    print("Employee deleted successfully!")


def show_deleted_employees():
    print("\n===== Deleted Employees History =====")
    if not deleted_employees:
        print("No deleted employees found.")
        return
    display_deleted_paginated(deleted_employees)


def display_deleted_paginated(records):
    total_pages = (len(records) + PAGE_SIZE - 1) // PAGE_SIZE
    page = 1
    while True:
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        print(f"\nDeleted Page {page}/{total_pages}")
        for index, emp in enumerate(records[start:end], start=start + 1):
            print(
                f"{index}. {emp.emp_id} | {emp.name:<40} | {emp.get_type():<10} | Salary: {format_money(emp.calculate_salary())}"
            )
        if total_pages == 1:
            return
        nav = get_non_empty_choice("n=next, p=prev, q=quit: ").lower()
        if nav == "n" and page < total_pages:
            page += 1
        elif nav == "p" and page > 1:
            page -= 1
        elif nav == "q":
            return
        else:
            print("Invalid navigation input.")


def restore_deleted_employee():
    show_deleted_employees()
    if not deleted_employees:
        return

    emp_id = get_non_empty_choice("Enter Employee ID to restore: ")
    emp = find_deleted_employee_by_id(emp_id)
    if not emp:
        print("Deleted employee not found!")
        return
    if find_employee_by_id(emp.emp_id):
        print("An active employee with this ID already exists. Cannot restore.")
        return

    deleted_employees.remove(emp)
    employees.append(emp)
    emp.updated_at = now_ts()
    used_emp_ids.add(emp.emp_id)
    log_event("RESTORE", emp.emp_id, "Employee restored from history")
    save_data()
    print("Employee restored successfully!")


def search_employee():
    if not employees and not deleted_employees:
        print("No employees available to search.")
        return
    keyword = normalize_spaces(get_non_empty_choice("Enter Employee ID or Name to search: ")).lower()
    active_matches = [
        emp
        for emp in employees
        if keyword in emp.emp_id.lower() or keyword in emp.name.lower()
    ]
    deleted_matches = [
        emp
        for emp in deleted_employees
        if keyword in emp.emp_id.lower() or keyword in emp.name.lower()
    ]
    if not active_matches and not deleted_matches:
        print("No matching employees found.")
        return
    if active_matches:
        print("\nActive employee matches:")
        display_employee_records(active_matches, show_summary=False)
    if deleted_matches:
        print("\nDeleted employee matches:")
        display_employee_records(deleted_matches, show_summary=False)


def export_report():
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = f"payroll_report_{timestamp}.txt"
    csv_path = f"payroll_report_{timestamp}.csv"
    json_path = f"payroll_export_{timestamp}.json"
    lines = []
    lines.append("Payroll Report")
    lines.append(f"Generated at: {now_ts()}")
    lines.append("-" * 70)
    total = 0.0
    for emp in employees:
        salary = emp.calculate_salary()
        total += salary
        lines.append(
            f"{emp.emp_id} | {emp.name} | {emp.get_type()} | Salary: {format_money(salary)}"
        )
    lines.append("-" * 70)
    lines.append(f"Total Employees: {len(employees)}")
    lines.append(f"Total Payroll: {format_money(total)}")
    with open(report_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))
    with open(csv_path, "w", encoding="utf-8", newline="") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(["Employee ID", "Name", "Type", "Salary"])
        for emp in employees:
            writer.writerow([emp.emp_id, emp.name, emp.get_type(), f"{emp.calculate_salary():.2f}"])
    export_payload = {
        "generated_at": now_ts(),
        "active_employees": [emp.to_dict() for emp in employees],
        "deleted_employees": [emp.to_dict() for emp in deleted_employees],
        "event_log": event_log[-500:],
    }
    with open(json_path, "w", encoding="utf-8") as jf:
        json.dump(export_payload, jf, indent=2)
    export_hash = hash_text(json.dumps(export_payload, sort_keys=True))
    with open(f"{json_path}.sha256", "w", encoding="utf-8") as hf:
        hf.write(export_hash)
    print(f"Report exported to {report_path}")
    print(f"CSV exported to {csv_path}")
    print(f"JSON exported to {json_path} (hash: {json_path}.sha256)")


def authenticate_admin():
    if auth_state["locked_until"] and datetime.now() < auth_state["locked_until"]:
        remaining = int((auth_state["locked_until"] - datetime.now()).total_seconds())
        print(f"Too many failed attempts. Try again in {remaining} seconds.")
        return False
    if is_session_active():
        return True
    pin = prompt_secret("Enter admin PIN: ").strip()
    if verify_pin(pin):
        auth_state["failed_attempts"] = 0
        admin_session["authenticated_at"] = datetime.now()
        return True
    auth_state["failed_attempts"] += 1
    attempts_left = MAX_LOGIN_ATTEMPTS - auth_state["failed_attempts"]
    if attempts_left <= 0:
        auth_state["locked_until"] = datetime.now() + timedelta(seconds=LOCKOUT_SECONDS)
        auth_state["failed_attempts"] = 0
        print(f"Authentication failed. Locked for {LOCKOUT_SECONDS} seconds.")
    else:
        print(f"Authentication failed. Attempts left: {attempts_left}")
    return False


def is_session_active():
    auth_at = admin_session["authenticated_at"]
    if not auth_at:
        return False
    if datetime.now() - auth_at > timedelta(minutes=SESSION_TIMEOUT_MINUTES):
        admin_session["authenticated_at"] = None
        print("Admin session expired.")
        return False
    return True


def logout_admin():
    admin_session["authenticated_at"] = None
    print("Admin logged out.")


def load_config():
    global config
    default_config = {
        "pin_hash": "",
        "max_salary": MAX_SALARY,
        "max_stipend": MAX_STIPEND,
        "max_hourly_rate": MAX_HOURLY_RATE,
        "max_hours_worked": MAX_HOURS_WORKED,
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as cf:
                config = json.load(cf)
        except (json.JSONDecodeError, OSError):
            config = default_config
    else:
        config = default_config
    if not config.get("pin_hash"):
        setup_initial_pin()
    save_config()


def save_config():
    with open(CONFIG_FILE, "w", encoding="utf-8") as cf:
        json.dump(config, cf, indent=2)


def setup_initial_pin():
    print("\nNo admin PIN configured. Create one now.")
    while True:
        first = prompt_secret("Create new admin PIN (min 4 digits): ").strip()
        second = prompt_secret("Confirm admin PIN: ").strip()
        if not re.fullmatch(r"\d{4,}", first):
            print("PIN must be at least 4 digits.")
            continue
        if first != second:
            print("PINs do not match.")
            continue
        config["pin_hash"] = hash_text(first)
        print("Admin PIN configured.")
        return


def verify_pin(pin):
    return hash_text(pin) == config.get("pin_hash", "")


def prompt_secret(prompt):
    # Fallback to regular input in non-interactive sessions.
    if not sys.stdin.isatty():
        return input(prompt)
    try:
        return getpass.getpass(prompt)
    except Exception:
        return input(prompt)


def change_admin_pin():
    if not authenticate_admin():
        return
    setup_initial_pin()
    save_config()
    print("Admin PIN changed successfully.")


def manual_backup():
    ensure_archive_dir()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = os.path.join(ARCHIVE_DIR, f"manual_backup_{timestamp}.json")
    save_data()
    shutil.copy2(DATA_FILE, dest)
    print(f"Manual backup created: {dest}")


def show_event_logs():
    if not event_log:
        print("No events logged yet.")
        return
    keyword = input("Filter logs by Employee ID/Action (optional): ").strip().lower()
    records = event_log
    if keyword:
        records = [
            e
            for e in event_log
            if keyword in e["emp_id"].lower() or keyword in e["action"].lower() or keyword in e["details"].lower()
        ]
    if not records:
        print("No matching logs.")
        return
    for item in records[-100:]:
        print(f"{item['timestamp']} | {item['action']:<8} | {item['emp_id']:<8} | {item['details']}")


def undo_last_action():
    if not undo_stack:
        print("Nothing to undo in this session.")
        return
    action = undo_stack.pop()
    if action["action"] == "DELETE":
        emp = build_employee(action["employee"])
        if emp and not find_employee_by_id(emp.emp_id):
            if find_deleted_employee_by_id(emp.emp_id):
                deleted = find_deleted_employee_by_id(emp.emp_id)
                deleted_employees.remove(deleted)
            employees.append(emp)
            log_event("UNDO", emp.emp_id, "Undid delete operation")
    elif action["action"] == "UPDATE":
        before = build_employee(action["before"])
        if before:
            current = find_employee_by_id(before.emp_id)
            if current:
                employees.remove(current)
            employees.append(before)
            log_event("UNDO", before.emp_id, "Undid update operation")
    elif action["action"] == "ADD":
        added = find_employee_by_id(action["employee_id"])
        if added:
            employees.remove(added)
            if not find_deleted_employee_by_id(added.emp_id):
                deleted_employees.append(added)
            log_event("UNDO", added.emp_id, "Undid add operation")
    save_data()
    print("Undo completed.")


def deleted_history_menu():
    print("\nDeleted Employee Options:")
    print("1. View Deleted Employees")
    print("2. Restore Deleted Employee")
    print("3. View Event Logs")
    deleted_choice = get_non_empty_choice("Enter your choice: ")
    if deleted_choice == "1":
        show_deleted_employees()
    elif deleted_choice == "2":
        if authenticate_admin():
            restore_deleted_employee()
    elif deleted_choice == "3":
        show_event_logs()
    else:
        print("Invalid deleted employee option!")


def main():
    load_config()
    load_data()
    try:
        while True:
            print("\n===== Payroll Management System =====")
            print("1. Add Employee")
            print("2. Display Payroll")
            print("3. Update Employee")
            print("4. Delete Employee")
            print("5. Deleted Employee History / Restore")
            print("6. Search Employee")
            print("7. Export Payroll Report")
            print("8. View Event Logs")
            print("9. Manual Backup")
            print("10. Undo Last Action")
            print("11. Change Admin PIN")
            print("12. Logout Admin")
            print("13. Exit")

            choice = get_non_empty_choice("Enter your choice: ")

            if choice == "1":
                if authenticate_admin():
                    add_employee()
            elif choice == "2":
                display_payroll()
            elif choice == "3":
                if authenticate_admin():
                    update_employee_details()
            elif choice == "4":
                if authenticate_admin():
                    delete_employee()
            elif choice == "5":
                deleted_history_menu()
            elif choice == "6":
                search_employee()
            elif choice == "7":
                export_report()
            elif choice == "8":
                show_event_logs()
            elif choice == "9":
                if authenticate_admin():
                    manual_backup()
            elif choice == "10":
                if authenticate_admin():
                    undo_last_action()
            elif choice == "11":
                change_admin_pin()
            elif choice == "12":
                logout_admin()
            elif choice == "13":
                save_data()
                print("Exiting Program...")
                break
            else:
                print("Invalid Choice! Please try again.")
    except (KeyboardInterrupt, EOFError):
        save_data()
        print("\nInterrupted safely. Data has been saved.")


if __name__ == "__main__":
    main()