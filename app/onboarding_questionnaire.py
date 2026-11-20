"""The question definitions and server-side validation for onboarding drafts."""

import json
import re
from pathlib import Path

SECTIONS = json.loads(Path(__file__).with_name("onboarding_questions.json").read_text(encoding="utf-8"))
LAST_STEP = len(SECTIONS)
NEW_NUMBER = "New number required"
ROSTER_KEYS = {"name", "phone", "role", "coverage"}
ROSTER_ROLES = {"Staff", "Broker"}


def applies(field, answers):
    condition = field.get("when")
    if condition is None:
        return True
    value = answers.get(condition["field"])
    if "is" in condition:
        return value == condition["is"]
    return bool(value) and str(value).casefold() != condition["is_not"].casefold()


def international_number(value):
    digits = re.sub(r"[ ()-]", "", value)
    return re.fullmatch(r"\+[1-9][0-9]{6,14}", digits) is not None


def normalize(field, value):
    kind = field["type"]
    if kind == "checkboxes":
        if not isinstance(value, list) or any(v not in field["options"] for v in value):
            raise ValueError("Choose from the listed options.")
        return [option for option in field["options"] if option in value]
    if kind == "roster":
        return normalize_roster(value)
    if not isinstance(value, str):
        raise TypeError("Enter a text answer.")
    value = value.strip()
    if not value:
        return ""
    limit = 3000 if kind == "textarea" else 250
    if len(value) > limit or "\x00" in value:
        raise ValueError(f"Use up to {limit} characters and remove unsupported characters.")
    if kind == "select" and value not in field["options"]:
        raise ValueError("Choose from the listed options.")
    if kind == "whatsapp_number" and value.casefold() == NEW_NUMBER.casefold():
        return NEW_NUMBER
    if kind in {"phone", "whatsapp_number"} and not international_number(value):
        raise ValueError("Enter a phone number with its country code, starting with +.")
    return value


def normalize_roster(value):
    if not isinstance(value, list) or len(value) > 50:
        raise ValueError("Enter up to 50 people.")
    result = []
    for index, row in enumerate(value, 1):
        if not isinstance(row, dict) or row.keys() != ROSTER_KEYS:
            raise ValueError(f"Check the fields for person {index}.")
        person = {key: text.strip() for key, text in row.items()}
        if not any(person.values()):
            continue
        if not all(person.values()) or any(len(v) > 250 or "\x00" in v for v in person.values()):
            raise ValueError(f"Enter the name, number, role and area for person {index}.")
        if person["role"] not in ROSTER_ROLES or not international_number(person["phone"]):
            raise ValueError(f"Check the role and international WhatsApp number for person {index}.")
        result.append(person)
    return result


def validate(step, answers, email, *, complete):
    fields = SECTIONS[step - 1]["fields"]
    writable = {field["key"] for field in fields if field["type"] != "verified_email"}
    if answers.keys() - writable:
        return {}, {"_section": "This section contains an unsupported answer. Reload the questionnaire."}
    normalized, errors = {}, {}
    for field in fields:
        key = field["key"]
        if field["type"] == "verified_email":
            if not email:
                errors[key] = "Sign in with your invited email address."
        elif applies(field, normalized):
            if key in answers:
                try:
                    value = normalize(field, answers[key])
                except (TypeError, ValueError) as exc:
                    errors[key] = str(exc)
                else:
                    if value:
                        normalized[key] = value
            if complete and field["required"] and key not in normalized and key not in errors:
                errors[key] = "Enter an answer to continue."
    return normalized, errors


def completed_steps(answers, email):
    return [
        step for step in range(1, LAST_STEP + 1)
        if not validate(step, answers.get(str(step), {}), email, complete=True)[1]
    ]
