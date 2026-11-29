"""Shared input rules for account forms: login emails, person names and new passwords."""
from typing import Annotated, Optional

from typing import ClassVar

from pydantic import AfterValidator, BaseModel, BeforeValidator, EmailStr, TypeAdapter, ValidationError, model_validator

MIN_ACCOUNT_PASSWORD = 8
MAX_PASSWORD_BYTES = 72  # bcrypt ignores anything after 72 bytes


def normalize_email(value):
    """Emails are case-insensitive identifiers: store and compare them trimmed and lower-cased."""
    return value.strip().lower() if isinstance(value, str) else value


def check_new_password(value: str) -> str:
    if len(value) < MIN_ACCOUNT_PASSWORD:
        raise ValueError(f"The password must have at least {MIN_ACCOUNT_PASSWORD} characters")
    if len(value.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError("The password must not exceed 72 bytes")
    return value


def _optional_new_password(value: Optional[str]) -> Optional[str]:
    """In an edit form an empty password means "keep the current one"."""
    if value is None or not value.strip():
        return None
    return check_new_password(value)


def _name(max_length: int):
    def check(value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("This field is required")
        if len(value) > max_length:
            raise ValueError(f"This field must not exceed {max_length} characters")
        return value
    return check


LoginEmail = Annotated[EmailStr, BeforeValidator(normalize_email)]
NewPassword = Annotated[str, AfterValidator(check_new_password)]
OptionalNewPassword = Annotated[Optional[str], AfterValidator(_optional_new_password)]
# users.firstname / users.lastname are VARCHAR(50); guardians' names are VARCHAR(100).
PersonName = Annotated[str, AfterValidator(_name(50))]
GuardianName = Annotated[str, AfterValidator(_name(100))]


class PartialUpdate(BaseModel):
    """Base for edit forms: a field may be left out, but a required one cannot be sent as null.

    Without this, {"firstname": null} reached the database (NOT NULL) and came back as a 409
    "already exists", and {"email": null} crashed the handler with a 500.
    """

    NOT_NULL: ClassVar[tuple[str, ...]] = ()

    @model_validator(mode="after")
    def _reject_required_nulls(self):
        empty = [name for name in self.NOT_NULL if name in self.model_fields_set and getattr(self, name) is None]
        if empty:
            raise ValueError(f"These fields cannot be empty: {', '.join(empty)}")
        return self


_login_email = TypeAdapter(LoginEmail)


def validate_login_email(value) -> str:
    """Check an email with the same rules as the sign-in forms (endpoints that take a raw dict).

    An address the login form rejects (e.g. a reserved domain such as .test) would create an
    account nobody can ever sign in to.
    """
    try:
        return str(_login_email.validate_python(value))
    except ValidationError as exc:
        raise ValueError("Enter a valid e-mail address") from exc
