from django.template import Context, Template

TEMPLATES = {
    "rejected": (
        "Leave Request Rejected: {{ leave_type }} ({{ start_date }} – {{ end_date }})",
        """Hi {{ recipient_name }},

Your leave request has been rejected.

Details:
- Employee: {{ employee_name }}
- Leave Type: {{ leave_type }}
- Dates: {{ start_date }} to {{ end_date }} ({{ days }} day(s))
- Reviewed By: {{ reviewer_name }} ({{ reviewer_role }})
- Reason / Note: {{ note }}

Portal: {{ portal_url }}""",
    ),
    "scheduler_approved": (
        "Leave Approved (Final): {{ employee_name }} — {{ leave_type }} ({{ start_date }} – {{ end_date }})",
        """Hi {{ recipient_name }},

The following leave request has received final approval from the Scheduler.

Details:
- Employee: {{ employee_name }} ({{ username }})
- Program: {{ program }}
- Leave Type: {{ leave_type }}
- Dates: {{ start_date }} to {{ end_date }} ({{ days }} day(s))
- Ops Reviewer: {{ ops_reviewer }}
- Scheduler Reviewer: {{ scheduler_reviewer }}
- Note: {{ note }}

Portal: {{ portal_url }}""",
    ),
    "booked": (
        "New Leave Request: {{ employee_name }} — {{ leave_type }} ({{ start_date }} – {{ end_date }})",
        """Hi {{ recipient_name }},

A new leave request has been submitted and is awaiting review.

Details:
- Employee: {{ employee_name }} ({{ username }})
- Program: {{ program }}
- Leave Type: {{ leave_type }}
- Dates: {{ start_date }} to {{ end_date }} ({{ days }} day(s))
- Booked By: {{ booked_by }}
- Comment: {{ comment }}

Portal: {{ portal_url }}""",
    ),
    "ops_forwarded_to_scheduler": (
        "Action Required — Ready for Scheduler Review: {{ employee_name }} ({{ start_date }} – {{ end_date }})",
        """Hi {{ recipient_name }},

Operations Management has approved this leave request and forwarded it to the Scheduler.

Details:
- Employee: {{ employee_name }} ({{ username }})
- Program: {{ program }}
- Leave Type: {{ leave_type }}
- Dates: {{ start_date }} to {{ end_date }} ({{ days }} day(s))
- Ops Reviewer: {{ ops_reviewer }}
- Ops Note: {{ note }}

Portal: {{ portal_url }}""",
    ),
    "manual_added": (
        "Manual Leave Added & Approved: {{ employee_name }} — {{ leave_type }} ({{ start_date }} – {{ end_date }})",
        """Hi {{ recipient_name }},

A leave entry has been manually added and approved.

Details:
- Employee: {{ employee_name }} ({{ username }})
- Program: {{ program }}
- Leave Type: {{ leave_type }}
- Dates: {{ start_date }} to {{ end_date }} ({{ days }} day(s))
- Added By: {{ added_by }} ({{ actor_role }})
- Note: {{ note }}

Portal: {{ portal_url }}""",
    ),
}


def render_leave_email(template_key: str, context: dict) -> tuple[str, str]:
    subj_tpl, body_tpl = TEMPLATES[template_key]
    ctx = Context(context)
    return Template(subj_tpl).render(ctx).strip(), Template(body_tpl).render(ctx).strip()