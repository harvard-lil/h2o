"""
Changes that H2O staff make to content that belongs to authors.

A StaffEdit is one occasion on which staff change authors' content, and a
StaffEditItem records what one node held before and after. A node stays where it
is in its casebook, with the same id and URL. What changes is the content of its
TextBlock, its headnote, or both. LegalDocuments are shared between casebooks and
are never changed here.

Which text to change, and what to change it to, comes from a decision file. This
module does not judge content. A decision names a field ("content" or "headnote"),
the sha256 of a stored value of that field, and the text to store in its place;
every node whose stored value has that hash is changed, in every casebook state.
The hash is of the value's UTF-8 bytes, which in PostgreSQL is

    encode(sha256(convert_to(content, 'UTF8')), 'hex')

so a decision file can be prepared from a database dump.

A staff edit changes a node once. Afterwards the node is its author's to edit
like any other, including putting back what was removed. A node that points at
an item of a staff edit is never edited by that staff edit again, whatever it
holds, and the pointer travels with the node into drafts and clones. Restoring
one node at its author's request (revert with a node id) keeps the pointer for
the same reason. Reverting the whole edit clears the pointers, which undoes the
run and lets it be applied again.

An edit goes through the models' save() methods, so replacement text is sanitized
like any other and history rows are written with a change reason. Each changed
node also gets an entry in its casebook's change history.

A revert writes the recorded text back as it was recorded, with a history row and
without sanitizing it again. Text saved under the sanitizer's earlier rules is
stored in forms the sanitizer would now rewrite, such as "&nbsp;" for a
non-breaking space. Written back unchanged, it has the hash it had before the
edit and matches the same decision.

apply_staff_edit() and revert_staff_edit() can divide their work among worker
processes. Each node is changed in a transaction of its own, so the workers do
not wait on one another and an interrupted run can be run again.

export_candidates() lists the distinct values a set of nodes holds, with their
hashes, as the starting point for a decision file.
"""

import csv
import hashlib
import json
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from itertools import batched
from multiprocessing import get_context

from django.db import connection, transaction
from django.db.models import CharField, Func, Q
from django.utils import timezone
from simple_history.utils import bulk_create_with_history, bulk_update_with_history

from . import staff_edit_workers
from .models import (
    Casebook,
    CasebookEditLog,
    ContentAnnotation,
    ContentNode,
    StaffEditItem,
    TextBlock,
)

FIELDS = ("content", "headnote")
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

# Outcome.status values
APPLIED = "applied"
WOULD_APPLY = "would apply"
NO_LONGER_MATCHES = "skipped: no longer matches a decision"
SHARED_TEXT_BLOCK = "skipped: text block is used by more than one node"
NODE_GONE = "skipped: node no longer exists"
REVERTED = "reverted"
WOULD_REVERT = "would revert"
CHANGED_SINCE_EDIT = "skipped: changed since the staff edit"
ALREADY_EDITED = "skipped: this staff edit has already edited the node"

STAFF_EDIT_LOGGED = CasebookEditLog.ChangeType.STAFF_EDIT.value

# How many nodes or items a worker process takes at a time.
WORKER_BATCH_SIZE = 50


def sha256_hex(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Sha256Hex(Func):
    """The sha256 of a text column's UTF-8 bytes, hex encoded: the value sha256_hex() returns."""

    template = "encode(sha256(convert_to(%(expressions)s, 'UTF8')), 'hex')"
    output_field = CharField()


@dataclass(frozen=True)
class Replacement:
    text: str
    # Only meaningful for "content". If true, annotations stay and are shifted to
    # follow the surviving text, as they are when an author edits. If false they are
    # deleted, which is right when the whole text is replaced.
    keep_annotations: bool = False


@dataclass
class Decisions:
    content: dict[str, Replacement] = field(default_factory=dict)
    headnote: dict[str, Replacement] = field(default_factory=dict)


def decisions_from_dicts(values):
    """Rebuild the Decisions that dataclasses.asdict() turned into dicts."""
    return Decisions(
        **{
            name: {sha256: Replacement(**rule) for sha256, rule in rules.items()}
            for name, rules in values.items()
        }
    )


def load_decisions(lines):
    r"""
    Parse a decision file: one JSON object per line.

        {"field": "content", "sha256": "<hex>", "replacement": "<p>...</p>", "annotations": "delete"}
        {"field": "content", "sha256": "<hex>", "replacement": "<p>...</p>", "annotations": "keep"}
        {"field": "headnote", "sha256": "<hex>", "replacement": ""}

    "annotations" is required for content and not allowed for headnotes, which have none.

    >>> row = '{"field": "headnote", "sha256": "' + "ab" * 32 + '", "replacement": ""}'
    >>> load_decisions([row, "", "  "]).headnote
    {'abababababababababababababababababababababababababababababababab': Replacement(text='', keep_annotations=False)}
    >>> load_decisions([row, row])
    Traceback (most recent call last):
    ...
    ValueError: line 2: a second decision for the same headnote sha256
    """
    decisions = Decisions()
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as e:
            raise ValueError(f"line {number}: not valid JSON ({e})") from e
        if not isinstance(row, dict):
            raise ValueError(f"line {number}: expected a JSON object")

        field_name = row.get("field")
        allowed = {"field", "sha256", "replacement"}
        if field_name == "content":
            allowed.add("annotations")
        elif field_name != "headnote":
            raise ValueError(f'line {number}: "field" must be one of {FIELDS}')
        if unknown := set(row) - allowed:
            raise ValueError(f"line {number}: unexpected keys {sorted(unknown)}")

        sha256 = row.get("sha256")
        if (
            not isinstance(sha256, str)
            or len(sha256) != 64
            or set(sha256) - set("0123456789abcdef")
        ):
            raise ValueError(f'line {number}: "sha256" must be 64 lowercase hex characters')
        if sha256 == EMPTY_SHA256:
            raise ValueError(
                f"line {number}: the sha256 of empty text would match every empty field"
            )

        text = row.get("replacement")
        if not isinstance(text, str):
            raise ValueError(f'line {number}: "replacement" must be a string')

        keep_annotations = False
        if field_name == "content":
            if row.get("annotations") not in ("delete", "keep"):
                raise ValueError(f'line {number}: "annotations" must be "delete" or "keep"')
            keep_annotations = row["annotations"] == "keep"

        by_hash = getattr(decisions, field_name)
        if sha256 in by_hash:
            raise ValueError(f"line {number}: a second decision for the same {field_name} sha256")
        by_hash[sha256] = Replacement(text, keep_annotations)
    return decisions


@dataclass
class Outcome:
    status: str
    node_id: int
    casebook_id: int | None = None
    casebook_state: str = ""
    ordinals: str = ""
    fields: str = ""
    item_id: int | None = None


def _outcome(status, node, fields=(), item=None):
    state = Casebook.objects.filter(pk=node.casebook_id).values_list("state", flat=True).first()
    return Outcome(
        status=status,
        node_id=node.id,
        casebook_id=node.casebook_id,
        casebook_state=state or "",
        ordinals=".".join(str(o) for o in node.ordinals),
        fields=" ".join(fields),
        item_id=item.id if item else None,
    )


def find_target_node_ids(decisions):
    """
    Return the ids of all nodes that hold text matching a decision, in id order.
    The hashing is done by the database.
    """
    node_ids = set()
    if decisions.content:
        text_blocks = TextBlock.objects.annotate(sha256=Sha256Hex("content")).filter(
            sha256__in=list(decisions.content)
        )
        node_ids.update(
            ContentNode.objects.filter(
                resource_type="TextBlock", resource_id__in=text_blocks.values("id")
            )
            .order_by()
            .values_list("id", flat=True)
        )
    if decisions.headnote:
        node_ids.update(
            ContentNode.objects.annotate(sha256=Sha256Hex("headnote"))
            .filter(sha256__in=list(decisions.headnote))
            .order_by()
            .values_list("id", flat=True)
        )
    return sorted(node_ids)


def _annotation_snapshot(node):
    return [
        {
            "id": a.id,
            "kind": a.kind,
            "content": a.content,
            "global_start_offset": a.global_start_offset,
            "global_end_offset": a.global_end_offset,
            "created_at": a.created_at.isoformat(),
        }
        for a in node.annotations.order_by("id")
    ]


@transaction.atomic
def apply_to_node(staff_edit, node_id, decisions, dry_run=False):
    """
    Apply whichever decisions match the node's current text, and return an Outcome.
    The node is read again here under a lock, so text that changed after the caller
    found the node is judged as it now stands.

    See main/test/test_staff_edits.py
    """
    node = ContentNode.objects.select_for_update().filter(pk=node_id).first()
    if node is None:
        return Outcome(NODE_GONE, node_id)

    text_block = content_rule = None
    if node.resource_type == "TextBlock" and node.resource_id:
        text_block = TextBlock.objects.select_for_update().filter(pk=node.resource_id).first()
        if text_block:
            content_rule = decisions.content.get(sha256_hex(text_block.content))
    headnote_rule = decisions.headnote.get(sha256_hex(node.headnote)) if node.headnote else None

    fields = [
        name for name, rule in (("content", content_rule), ("headnote", headnote_rule)) if rule
    ]
    if not fields:
        return _outcome(NO_LONGER_MATCHES, node)
    if (
        content_rule
        and ContentNode.objects.filter(resource_type="TextBlock", resource_id=text_block.id)
        .exclude(pk=node.pk)
        .exists()
    ):
        # Cloning gives every node its own TextBlock, so this is not expected. A
        # shared block would need one item per node from a single change of text.
        return _outcome(SHARED_TEXT_BLOCK, node, fields)
    if StaffEditItem.objects.filter(pk=node.staff_edit_item_id, staff_edit=staff_edit).exists():
        # The author has put back, or written, text that matches a decision.
        return _outcome(ALREADY_EDITED, node, fields)
    if dry_run:
        return _outcome(WOULD_APPLY, node, fields)

    outcome = _outcome(APPLIED, node, fields)
    before = {"title": node.title}
    after = {}
    item = StaffEditItem.objects.create(
        staff_edit=staff_edit,
        node=node,
        casebook_id=node.casebook_id,
        casebook_state=outcome.casebook_state,
        ordinals=node.ordinals,
        before=before,
        after=after,
    )
    reason = f"Staff edit: {staff_edit.slug}"

    if content_rule:
        before["content"] = text_block.content
        before["annotations"] = _annotation_snapshot(node)
        if not content_rule.keep_annotations:
            node.annotations.all().delete()
        text_block.content = content_rule.text
        text_block._change_reason = reason
        text_block.save()
        after["content"] = text_block.content
        after["annotations_deleted"] = not content_rule.keep_annotations
        if content_rule.keep_annotations:
            _invalidate_annotations_on_new_text(node, before, after, reason)
    if headnote_rule:
        before["headnote"] = node.headnote
        node.headnote = headnote_rule.text

    node.staff_edit_item = item
    node.staff_edit_notice_hidden = False
    node.reading_length = None
    node._change_reason = reason
    node.save()
    if headnote_rule:
        after["headnote"] = node.headnote
    item.save()
    if node.casebook_id:
        CasebookEditLog.objects.create(
            casebook_id=node.casebook_id, content=node, change=STAFF_EDIT_LOGGED
        )

    outcome.item_id = item.id
    return outcome


def _invalidate_annotations_on_new_text(node, before, after, reason):
    """
    Mark invalid each kept annotation that now covers words it did not cover before
    the edit.

    Saving the text block moves annotations by comparing the old text with the new
    character by character. Where a passage was replaced by a note, the comparison
    can pair stray characters of the passage with characters of the note, and an
    annotation on the passage is then carried onto the note. An annotation that
    stayed on the author's words, or was cut back to them, covers a part of what
    it covered before.
    """
    before_text = ContentAnnotation.text_from_html(before["content"])
    after_text = ContentAnnotation.text_from_html(after["content"])
    covered_before = {
        saved["id"]: before_text[saved["global_start_offset"] : saved["global_end_offset"]]
        for saved in before["annotations"]
        if saved["global_start_offset"] >= 0
    }
    moved = []
    for annotation in node.annotations.filter(id__in=covered_before, global_start_offset__gte=0):
        covered = after_text[annotation.global_start_offset : annotation.global_end_offset].strip()
        if not covered or covered not in covered_before[annotation.id]:
            annotation.global_start_offset = annotation.global_end_offset = -1
            moved.append(annotation)
    if moved:
        bulk_update_with_history(
            moved,
            ContentAnnotation,
            ["global_start_offset", "global_end_offset"],
            default_change_reason=reason,
        )


def _in_workers(workers, progress, ids, work, staff_edit, decisions=None, **options):
    """
    Call `work`, a function of staff_edit_workers, on batches of `ids` in `workers`
    processes, and return its result for each id, in the order of `ids`.

    A worker reads what it is sent before it has set up Django, so it is sent
    only built-in types: the decisions go as dicts.
    """
    batches = [(batch, options) for batch in batched(ids, WORKER_BATCH_SIZE)]
    with ProcessPoolExecutor(
        max_workers=workers,
        mp_context=get_context("spawn"),
        initializer=staff_edit_workers.start,
        initargs=(
            connection.settings_dict["NAME"],
            staff_edit.pk,
            asdict(decisions) if decisions else None,
        ),
    ) as pool:
        results = (result for batch in pool.map(work, batches) for result in batch)
        return [result for _, result in zip(progress(ids), results)]


def apply_staff_edit(staff_edit, decisions, dry_run=False, progress=iter, workers=1):
    """
    Apply the decisions to every matching node. Returns a list of Outcomes.
    With `workers` above 1, that many processes share the nodes between them.
    """
    node_ids = find_target_node_ids(decisions)
    if workers > 1:
        return _in_workers(
            workers,
            progress,
            node_ids,
            staff_edit_workers.apply_to_nodes,
            staff_edit,
            decisions,
            dry_run=dry_run,
        )
    return [
        apply_to_node(staff_edit, node_id, decisions, dry_run=dry_run)
        for node_id in progress(node_ids)
    ]


def _store_as_recorded(instance, fields, reason):
    """
    Write `fields` of `instance` to the database as they stand, with a history row.
    save() is not called, so text fields are not sanitized on the way.
    """
    instance.updated_at = timezone.now()
    bulk_update_with_history(
        [instance], type(instance), [*fields, "updated_at"], default_change_reason=reason
    )
    instance.reset_original_state()


@transaction.atomic
def revert_item(item_id, dry_run=False, keep_pointer=False):
    """
    Put back what a StaffEditItem replaced, and return a list of Outcomes, one for
    each node that points at the item: the node that was edited and any copies made
    of it since, such as a draft.

    A node is restored only if it still holds exactly what the edit stored. A node
    whose author has changed it since is left as it is, still pointing at the item.
    Annotations made on a wholly replaced text after the edit are deleted, because
    their positions refer to the replacement text.
    A restored node's entry in its casebook's change history is removed.

    With keep_pointer, a restored node goes on pointing at the item, so that the
    staff edit is not applied to it again.

    See main/test/test_staff_edits.py
    """
    # Lock the item alone. Locking its staff edit as well would make reverts of
    # other items wait for this one.
    item = (
        StaffEditItem.objects.select_for_update(of=("self",))
        .select_related("staff_edit")
        .get(pk=item_id)
    )
    reason = f"Staff edit reverted: {item.staff_edit.slug}"
    fields = [name for name in FIELDS if name in item.after]
    outcomes = []

    for node in ContentNode.objects.select_for_update().filter(staff_edit_item=item).order_by("id"):
        text_block = None
        if "content" in item.after and node.resource_type == "TextBlock" and node.resource_id:
            text_block = TextBlock.objects.select_for_update().filter(pk=node.resource_id).first()
        if not item.matches(item.after, node, text_block.content if text_block else None):
            outcomes.append(_outcome(CHANGED_SINCE_EDIT, node, fields, item))
            continue
        if dry_run:
            outcomes.append(_outcome(WOULD_REVERT, node, fields, item))
            continue

        if "content" in item.after:
            if item.after["annotations_deleted"]:
                node.annotations.all().delete()
            else:
                # as saving the text block would: move the annotations to follow the text
                ContentAnnotation.update_annotations(
                    text_block.related_annotations(), text_block.content, item.before["content"]
                )
            text_block.content = item.before["content"]
            text_block.doc_class = text_block.identify_type()
            _store_as_recorded(text_block, ["content", "doc_class"], reason)
            _restore_annotations(node, item, reason)
        if "headnote" in item.after:
            node.headnote = item.before["headnote"]
            node.headnote_doc_class = node.identify_headnote_type()
        if not keep_pointer:
            node.staff_edit_item = None
            node.staff_edit_notice_hidden = False
        node.reading_length = None
        _store_as_recorded(
            node,
            [
                "headnote",
                "headnote_doc_class",
                "staff_edit_item",
                "staff_edit_notice_hidden",
                "reading_length",
            ],
            reason,
        )
        CasebookEditLog.objects.filter(content=node, change=STAFF_EDIT_LOGGED).delete()
        outcomes.append(_outcome(REVERTED, node, fields, item))

    if not dry_run and item.reverted_at is None:
        item.reverted_at = timezone.now()
        item.save()
    return outcomes


def _restore_annotations(node, item, reason):
    saved = item.before["annotations"]
    if item.after["annotations_deleted"]:
        bulk_create_with_history(
            [
                ContentAnnotation(
                    resource=node,
                    kind=a["kind"],
                    content=a["content"],
                    global_start_offset=a["global_start_offset"],
                    global_end_offset=a["global_end_offset"],
                )
                for a in saved
            ],
            ContentAnnotation,
            default_change_reason=reason,
        )
    elif node.id == item.node_id:
        # Saving the text block moved the surviving annotations back, but one that
        # sat inside removed text was marked invalid and cannot be moved. Set each
        # annotation that still exists to the position recorded before the edit.
        saved_by_id = {a["id"]: a for a in saved}
        annotations = list(node.annotations.filter(id__in=saved_by_id))
        for annotation in annotations:
            annotation.global_start_offset = saved_by_id[annotation.id]["global_start_offset"]
            annotation.global_end_offset = saved_by_id[annotation.id]["global_end_offset"]
        if annotations:
            bulk_update_with_history(
                annotations,
                ContentAnnotation,
                ["global_start_offset", "global_end_offset"],
                default_change_reason=reason,
            )


def revert_staff_edit(staff_edit, node_id=None, dry_run=False, progress=iter, workers=1):
    """
    Undo a StaffEdit, or restore one node. Returns a list of Outcomes.
    With `workers` above 1, that many processes share the items between them.

    Without node_id, every item is reverted and the restored nodes no longer point
    at their items: the run is undone and the edit can be applied again.

    With node_id, the item that node points at, or that was made for it, is
    reverted. This is how a block is restored at its author's request. The node
    goes on pointing at the item, so a later run of this staff edit leaves it alone.
    """
    items = StaffEditItem.objects.filter(staff_edit=staff_edit).order_by("id")
    if node_id is not None:
        pointed_at = (
            ContentNode.objects.filter(pk=node_id)
            .values_list("staff_edit_item_id", flat=True)
            .first()
        )
        items = items.filter(Q(node_id=node_id) | Q(pk=pointed_at))
    item_ids = list(items.values_list("id", flat=True))
    keep_pointer = node_id is not None
    if workers > 1:
        per_item = _in_workers(
            workers,
            progress,
            item_ids,
            staff_edit_workers.revert_items,
            staff_edit,
            dry_run=dry_run,
            keep_pointer=keep_pointer,
        )
    else:
        per_item = [
            revert_item(item_id, dry_run=dry_run, keep_pointer=keep_pointer)
            for item_id in progress(item_ids)
        ]
    return [outcome for outcomes in per_item for outcome in outcomes]


def set_notice_hidden(nodes, hidden):
    """
    Hide the notice of edit from readers, or show it to them again, on each of
    `nodes` (a ContentNode queryset) that staff have edited. Returns the number of
    nodes changed. This is the choice of the casebook's editors; the staff edit, its
    items and the nodes' text are not touched.

    See main/test/test_staff_edits.py
    """
    hidden = bool(hidden)
    changed = list(
        nodes.filter(staff_edit_item__isnull=False).exclude(staff_edit_notice_hidden=hidden)
    )
    for node in changed:
        node.staff_edit_notice_hidden = hidden
    bulk_update_with_history(
        changed,
        ContentNode,
        ["staff_edit_notice_hidden"],
        default_change_reason=(
            "Staff edit notice hidden from readers"
            if hidden
            else "Staff edit notice shown to readers"
        ),
    )
    return len(changed)


def summarize(outcomes):
    """Count outcomes by status and casebook state, as sorted (status, state, count) rows."""
    counts = Counter((o.status, o.casebook_state) for o in outcomes)
    return [(status, state, count) for (status, state), count in sorted(counts.items())]


def write_report(outcomes, path):
    """Write one CSV row per Outcome."""
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(Outcome.__dataclass_fields__))
        writer.writeheader()
        for outcome in outcomes:
            writer.writerow(asdict(outcome))


def select_nodes(title_regex=None, node_ids=None):
    """
    Return the nodes whose title matches `title_regex` (a PostgreSQL regular
    expression, matched without regard to case) or whose id is in `node_ids`.
    """
    if not title_regex and not node_ids:
        raise ValueError("Give a title regex, node ids, or both.")
    query = Q()
    if title_regex:
        query |= Q(title__iregex=title_regex)
    if node_ids:
        query |= Q(id__in=list(node_ids))
    return ContentNode.objects.filter(query)


def collect_candidates(nodes, batch_size=2000):
    """
    Return one row for each distinct value that `nodes`, a ContentNode queryset,
    hold in a field a decision can name: the content of their TextBlocks and their
    own headnotes. A row has the field, the sha256 a decision would use, the text,
    its length in words, how many of the nodes hold it and in which casebook
    states, and up to five of the titles it appears under. Rows are ordered by
    field, then by the number of nodes, largest first.

    See main/test/test_staff_edits.py
    """
    rows = {}

    def add(field, text, node):
        key = (field, sha256_hex(text))
        row = rows.get(key)
        if row is None:
            row = rows[key] = {
                "field": field,
                "sha256": key[1],
                "nodes": 0,
                "casebook_states": Counter(),
                "titles": [],
                "example_node_id": node["id"],
                "words": len(ContentAnnotation.text_from_html(text).split()),
                "text": text,
            }
        row["nodes"] += 1
        row["casebook_states"][node["casebook__state"] or ""] += 1
        if node["title"] not in row["titles"] and len(row["titles"]) < 5:
            row["titles"].append(node["title"])

    values = nodes.order_by("id").values(
        "id", "title", "headnote", "resource_type", "resource_id", "casebook__state"
    )
    for batch in batched(values.iterator(chunk_size=batch_size), batch_size):
        text_block_ids = [
            n["resource_id"]
            for n in batch
            if n["resource_type"] == "TextBlock" and n["resource_id"]
        ]
        contents = dict(
            TextBlock.objects.filter(id__in=text_block_ids).values_list("id", "content")
        )
        for node in batch:
            if node["headnote"]:
                add("headnote", node["headnote"], node)
            if node["resource_type"] == "TextBlock" and contents.get(node["resource_id"]):
                add("content", contents[node["resource_id"]], node)

    for row in rows.values():
        row["casebook_states"] = dict(sorted(row["casebook_states"].items()))
    return sorted(rows.values(), key=lambda row: (row["field"], -row["nodes"], row["sha256"]))


def write_candidates(rows, path):
    """Write the rows from collect_candidates as JSON lines."""
    with open(path, "w") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


ANNOTATION_KIND_LABELS = {
    "highlight": "Highlight",
    "elide": "Elision",
    "replace": "Replacement",
    "note": "Note",
    "link": "Link",
    "correction": "Correction",
}


def prior_version_context(item):
    """
    Return what a StaffEditItem replaced, arranged for display: the template context
    for staff_edit_prior_version.html.

    Each annotation is listed with the passage it covered. Annotation offsets count
    characters of the text of the content, without markup.

    See main/test/test_staff_edits.py
    """
    before = item.before
    annotations = []
    if "content" in before:
        text = ContentAnnotation.text_from_html(before["content"])
        for saved in before["annotations"]:
            start, end = saved["global_start_offset"], saved["global_end_offset"]
            in_text = start is not None and end is not None and 0 <= start < end
            annotations.append(
                {
                    "kind_label": ANNOTATION_KIND_LABELS.get(saved["kind"], saved["kind"]),
                    "passage": text[start:end] if in_text else "",
                    "content": saved["content"] or "",
                }
            )
    return {
        "item": item,
        "before": before,
        "has_content": "content" in before,
        "has_headnote": "headnote" in before,
        "annotations": annotations,
        "annotations_deleted": item.after.get("annotations_deleted", False),
    }
