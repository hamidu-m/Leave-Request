import re
from django.core.exceptions import ValidationError


class ComplexityPasswordValidator:
    """Require at least 1 uppercase letter, 1 digit, and 1 symbol."""

    def validate(self, password, user=None):
        errors = []
        if not re.search(r"[A-Z]", password or ""):
            errors.append("Password must contain at least one uppercase letter.")
        if not re.search(r"\d", password or ""):
            errors.append("Password must contain at least one number.")
        if not re.search(r"[^A-Za-z0-9]", password or ""):
            errors.append("Password must contain at least one symbol.")
        if errors:
            raise ValidationError(errors)

    def get_help_text(self):
        return (
            "Your password must contain at least 1 uppercase letter, "
            "1 number, and 1 symbol."
        )