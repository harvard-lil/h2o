"""
What a worker process of main.staff_edits runs.

A worker is a new Python process. It imports this module before Django is set
up, so nothing here imports models until start() has run.
"""

import django

_state = {}


def start(database_name, staff_edit_id, decisions):
    """
    Prepare a worker: set up Django, connect to the database the parent process
    uses, and keep the staff edit and the decisions for the calls that follow.
    `decisions` is None, or a Decisions as dataclasses.asdict() returns it.
    """
    django.setup()
    from django.db import connection

    from .models import StaffEdit
    from .staff_edits import decisions_from_dicts

    connection.settings_dict["NAME"] = database_name
    _state["staff_edit"] = StaffEdit.objects.get(pk=staff_edit_id)
    _state["decisions"] = decisions_from_dicts(decisions) if decisions else None


def apply_to_nodes(batch):
    """Return the Outcome of apply_to_node() for each node id."""
    from .staff_edits import apply_to_node

    node_ids, options = batch
    return [
        apply_to_node(_state["staff_edit"], node_id, _state["decisions"], **options)
        for node_id in node_ids
    ]


def revert_items(batch):
    """Return the list of Outcomes of revert_item() for each item id."""
    from .staff_edits import revert_item

    item_ids, options = batch
    return [revert_item(item_id, **options) for item_id in item_ids]
