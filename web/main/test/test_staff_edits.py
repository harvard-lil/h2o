import json
from contextlib import contextmanager

import pytest
from django.contrib.auth.models import AnonymousUser
from django.urls import reverse

from main import staff_edits
from main.models import (
    Casebook,
    CasebookEditLog,
    ContentAnnotation,
    ContentNode,
    StaffEdit,
    StaffEditItem,
    TextBlock,
)
from main.staff_edits import (
    ALREADY_EDITED,
    APPLIED,
    CHANGED_SINCE_EDIT,
    REVERTED,
    SHARED_TEXT_BLOCK,
    WOULD_APPLY,
    WOULD_REVERT,
    apply_staff_edit,
    collect_candidates,
    find_target_node_ids,
    load_decisions,
    prior_version_context,
    revert_item,
    revert_staff_edit,
    select_nodes,
    set_notice_hidden,
    sha256_hex,
    summarize,
    write_candidates,
    write_report,
)
from test.test_helpers import check_response, dump_annotated_text

NOTE = '<p>This text was removed. <a href="https://example.com/cite">Read it at the source</a>.</p>'
ANNOTATED = "<p>[highlight]Licensed[/highlight] text § 1. [note mine]It runs[/note] on.</p>"


@pytest.fixture
def staff_edit(db):
    return StaffEdit.objects.create(
        slug="license-ended", title="License ended", public_message="This text was removed."
    )


def decisions_for(field, text, replacement=NOTE, annotations="delete"):
    row = {"field": field, "sha256": sha256_hex(text), "replacement": replacement}
    if field == "content":
        row["annotations"] = annotations
    return load_decisions([json.dumps(row)])


def annotation_values(node):
    return list(
        node.annotations.order_by("id").values_list(
            "kind", "content", "global_start_offset", "global_end_offset"
        )
    )


def reload(node):
    """Fetch a node again, so that its cached resource is not reused."""
    return ContentNode.objects.get(pk=node.pk)


def reload_content(node_id):
    return ContentNode.objects.get(pk=node_id).resource.content


@contextmanager
def override_worker_batch_size(size):
    original = staff_edits.WORKER_BATCH_SIZE
    staff_edits.WORKER_BATCH_SIZE = size
    try:
        yield
    finally:
        staff_edits.WORKER_BATCH_SIZE = original


def set_text(node, html):
    node.resource.content = html
    node.resource.save()
    return node.resource.content


def test_replace_content(staff_edit, annotations_factory):
    casebook, node = annotations_factory("TextBlock", ANNOTATED)
    original = node.resource.content
    original_annotations = annotation_values(node)
    assert len(original_annotations) == 2
    node.reading_length = 99
    node.save()
    decisions = decisions_for("content", original)

    [outcome] = apply_staff_edit(staff_edit, decisions)

    node = reload(node)
    item = node.staff_edit_item
    assert outcome.status == APPLIED
    assert (outcome.node_id, outcome.casebook_id, outcome.item_id) == (
        node.id,
        casebook.id,
        item.id,
    )
    assert (outcome.casebook_state, outcome.ordinals, outcome.fields) == (
        "Public",
        "1.1",
        "content",
    )

    # the node keeps its place and holds the replacement; its annotations are gone
    assert node.ordinals == [1, 1]
    assert node.resource.content == NOTE
    assert node.annotations.count() == 0
    assert node.reading_length is None

    # the item holds what was there
    assert item.staff_edit == staff_edit
    assert (item.node_id, item.casebook_id, item.casebook_state) == (node.id, casebook.id, "Public")
    assert item.ordinals == [1, 1]
    assert item.before["title"] == node.title
    assert item.before["content"] == original
    assert [
        (a["kind"], a["content"], a["global_start_offset"], a["global_end_offset"])
        for a in item.before["annotations"]
    ] == original_annotations
    assert item.after == {"content": NOTE, "annotations_deleted": True}
    assert item.reverted_at is None

    # history records the reason
    reason = "Staff edit: license-ended"
    assert TextBlock.history.filter(id=node.resource_id).first().history_change_reason == reason
    assert ContentNode.history.filter(id=node.id).first().history_change_reason == reason

    # a second run finds nothing to do
    assert apply_staff_edit(staff_edit, decisions) == []
    assert StaffEditItem.objects.count() == 1


def test_replacement_is_sanitized(staff_edit, annotations_factory):
    _, node = annotations_factory("TextBlock", "<p>Licensed text.</p>")
    decisions = decisions_for(
        "content", node.resource.content, replacement=NOTE + "<script>alert(1)</script>"
    )

    apply_staff_edit(staff_edit, decisions)

    node = reload(node)
    assert "<script>" not in node.resource.content
    assert 'href="https://example.com/cite"' in node.resource.content
    assert node.staff_edit_item.after["content"] == node.resource.content


def test_replace_headnote_of_section(staff_edit, full_casebook_parts):
    casebook, section, *_ = full_casebook_parts
    section.headnote = "<p>Licensed text in a section headnote.</p>"
    section.save()
    original = section.headnote

    [outcome] = apply_staff_edit(staff_edit, decisions_for("headnote", original))

    section = reload(section)
    assert (outcome.status, outcome.fields) == (APPLIED, "headnote")
    assert section.headnote == NOTE
    assert section.staff_edit_item.before == {"title": section.title, "headnote": original}
    assert section.staff_edit_item.after == {"headnote": NOTE}

    [outcome] = revert_item(section.staff_edit_item_id)
    section = reload(section)
    assert outcome.status == REVERTED
    assert section.headnote == original
    assert section.staff_edit_item is None


def test_replace_content_and_headnote_in_one_item(staff_edit, full_casebook_parts):
    _, _, node, *_ = full_casebook_parts
    body = set_text(node, "<p>Licensed body.</p>")
    node.headnote = "<p>Licensed headnote.</p>"
    node.save()
    decisions = load_decisions(
        [
            json.dumps(
                {
                    "field": "content",
                    "sha256": sha256_hex(body),
                    "replacement": NOTE,
                    "annotations": "delete",
                }
            ),
            json.dumps(
                {"field": "headnote", "sha256": sha256_hex(node.headnote), "replacement": ""}
            ),
        ]
    )

    [outcome] = apply_staff_edit(staff_edit, decisions)

    node = reload(node)
    assert outcome.fields == "content headnote"
    assert node.resource.content == NOTE
    assert node.headnote == ""
    assert node.staff_edit_item.after == {
        "content": NOTE,
        "annotations_deleted": True,
        "headnote": "",
    }
    assert StaffEditItem.objects.count() == 1


def test_keep_annotations_shifts_them_and_revert_restores_them(staff_edit, annotations_factory):
    html = "<p>[highlight]Author[/highlight] says hello. [note mine]Licensed[/note] text here. [elide]Author ends[/elide].</p>"
    _, node = annotations_factory("TextBlock", html)
    original = node.resource.content
    original_annotations = annotation_values(node)
    replacement = "<p>Author says hello. Author ends.</p>"

    apply_staff_edit(staff_edit, decisions_for("content", original, replacement, "keep"))

    # annotations on the author's own words follow them; the one inside the removed
    # text is marked invalid, as it would be if the author had made the edit
    node = reload(node)
    assert (
        dump_annotated_text(node)
        == "<p>[highlight]Author[/highlight] says hello. [elide]Author ends[/elide].</p>"
    )
    assert node.annotations.count() == 3
    assert node.staff_edit_item.after == {"content": replacement, "annotations_deleted": False}

    [outcome] = revert_item(node.staff_edit_item_id)

    node = reload(node)
    assert outcome.status == REVERTED
    assert node.resource.content == original
    assert annotation_values(node) == original_annotations


def test_annotation_on_removed_text_is_not_carried_onto_the_note(staff_edit, annotations_factory):
    # the removed passage and the note share words, which a character-by-character
    # comparison of the two texts pairs up
    note = "<p>Model Penal Code § 2.02 appeared here under a license. Read the section at the source.</p>"
    html = (
        "<p>My [highlight]introduction[/highlight] to the section.</p>"
        "<blockquote><p>Model Penal Code § 2.02. [highlight]A person is not guilty of an offense unless he"
        " acted purposely[/highlight], knowingly, [note mine]recklessly or negligently[/note], as the law"
        " may require, with respect to each material element of the offense. Read the section.</p></blockquote>"
        "<p>My questions.</p>"
    )
    _, node = annotations_factory("TextBlock", html)
    original = node.resource.content
    original_annotations = annotation_values(node)
    start = original.index("<blockquote>")
    end = original.index("</blockquote>") + len("</blockquote>")

    apply_staff_edit(
        staff_edit,
        decisions_for("content", original, original[:start] + note + original[end:], "keep"),
    )

    node = reload(node)
    text = ContentAnnotation.text_from_html(node.resource.content)
    assert [
        text[first:last] if first >= 0 else None for _, _, first, last in annotation_values(node)
    ] == ["introduction", None, None]

    revert_item(node.staff_edit_item_id)

    node = reload(node)
    assert node.resource.content == original
    assert annotation_values(node) == original_annotations


def test_span_replaced_by_a_note_keeps_the_annotations_around_it(staff_edit, annotations_factory):
    html = (
        "<p>[highlight]My[/highlight] introduction to the rule, which [note straddle]ends here.</p>"
        "<blockquote><p>(1) Licensed[/note] black letter [highlight]one[/highlight].</p>"
        "<p>(2) Licensed black letter two.</p></blockquote>"
        "<p>My [elide]questions[/elide] about the rule.</p>"
    )
    _, node = annotations_factory("TextBlock", html)
    original = node.resource.content
    original_annotations = annotation_values(node)
    start = original.index("<blockquote>")
    end = original.index("</blockquote>") + len("</blockquote>")
    replacement = original[:start] + NOTE + original[end:]

    apply_staff_edit(staff_edit, decisions_for("content", original, replacement, "keep"))

    # Annotations on the author's own text stay on the same words. One that began in
    # the author's text and ran into the removed text ends where the author's text
    # does. One wholly inside the removed text is marked invalid.
    node = reload(node)
    kinds = {
        (kind, content): (first, last) for kind, content, first, last in annotation_values(node)
    }
    text = ContentAnnotation.text_from_html(node.resource.content)
    assert text[slice(*kinds[("elide", None)])] == "questions"
    assert text[slice(*kinds[("note", "straddle")])] == "ends here."
    assert sorted(
        (first, last) for kind, _, first, last in annotation_values(node) if kind == "highlight"
    ) == [(-1, -1), (0, 2)]

    revert_item(node.staff_edit_item_id)

    node = reload(node)
    assert node.resource.content == original
    assert annotation_values(node) == original_annotations


def test_revert_restores_text_and_annotations(staff_edit, annotations_factory):
    _, node = annotations_factory("TextBlock", ANNOTATED)
    original = node.resource.content
    original_annotations = annotation_values(node)
    apply_staff_edit(staff_edit, decisions_for("content", original))
    item_id = reload(node).staff_edit_item_id
    # an annotation the author made on the replacement text
    ContentAnnotation.objects.create(
        resource=node, kind="highlight", global_start_offset=0, global_end_offset=4
    )

    [dry] = revert_item(item_id, dry_run=True)
    assert dry.status == WOULD_REVERT
    assert reload(node).resource.content == NOTE
    assert StaffEditItem.objects.get(pk=item_id).reverted_at is None

    [outcome] = revert_staff_edit(staff_edit)

    node = reload(node)
    assert outcome.status == REVERTED
    assert node.resource.content == original
    assert annotation_values(node) == original_annotations
    assert node.staff_edit_item is None
    assert node.reading_length is None
    assert StaffEditItem.objects.get(pk=item_id).reverted_at is not None
    assert (
        TextBlock.history.filter(id=node.resource_id).first().history_change_reason
        == "Staff edit reverted: license-ended"
    )

    # the original text matches the decision again, so the edit can be reapplied
    [outcome] = apply_staff_edit(staff_edit, decisions_for("content", original))
    assert outcome.status == APPLIED
    assert StaffEditItem.objects.count() == 2


def test_revert_restores_text_the_sanitizer_would_rewrite(staff_edit, full_casebook_parts):
    """
    Text saved under earlier sanitizer rules comes back as it was stored, and
    matches its decision again.
    """
    _, section, node, *_ = full_casebook_parts
    content = "<p style='margin-left: 2em'>Licensed&nbsp;text.</p>"
    headnote = "<p>Licensed&nbsp;headnote.</p>"
    assert TextBlock.objects.create(content=content).content != content
    # stored as saving them now would not store them
    TextBlock.objects.filter(pk=node.resource_id).update(content=content)
    ContentNode.objects.filter(pk=section.pk).update(headnote=headnote)
    decisions = load_decisions(
        json.dumps(row)
        for row in (
            {
                "field": "content",
                "sha256": sha256_hex(content),
                "replacement": NOTE,
                "annotations": "delete",
            },
            {"field": "headnote", "sha256": sha256_hex(headnote), "replacement": NOTE},
        )
    )
    assert [o.status for o in apply_staff_edit(staff_edit, decisions)] == [APPLIED, APPLIED]
    updated_at = reload(node).updated_at

    outcomes = revert_staff_edit(staff_edit)

    assert [o.status for o in outcomes] == [REVERTED, REVERTED]
    node, section = reload(node), reload(section)
    assert node.resource.content == content
    assert section.headnote == headnote
    assert node.updated_at > updated_at
    for model, pk in ((TextBlock, node.resource_id), (ContentNode, section.pk)):
        latest = model.history.filter(id=pk).first()
        assert latest.history_change_reason == "Staff edit reverted: license-ended"
        assert latest.history_type == "~"
    assert TextBlock.history.filter(id=node.resource_id).first().content == content
    assert ContentNode.history.filter(id=section.pk).first().headnote == headnote

    assert [o.status for o in apply_staff_edit(staff_edit, decisions)] == [APPLIED, APPLIED]


@pytest.mark.django_db(transaction=True)
def test_apply_and_revert_in_worker_processes(staff_edit, full_casebook_parts_factory):
    texts = {}
    for _ in range(3):
        for node in full_casebook_parts_factory()[1:]:
            if node.resource_type == "TextBlock":
                texts[node.id] = f"<p>Licensed text of node {node.id}.</p>"
                TextBlock.objects.filter(pk=node.resource_id).update(content=texts[node.id])
    assert len(texts) > 4
    decisions = load_decisions(
        json.dumps(
            {
                "field": "content",
                "sha256": sha256_hex(text),
                "replacement": NOTE,
                "annotations": "delete",
            }
        )
        for text in texts.values()
    )
    seen = []

    def progress(ids):
        for i in ids:
            seen.append(i)
            yield i

    with override_worker_batch_size(2):
        dry = apply_staff_edit(staff_edit, decisions, dry_run=True, workers=2)
        assert [(o.node_id, o.status) for o in dry] == [(i, WOULD_APPLY) for i in sorted(texts)]
        assert not StaffEditItem.objects.exists()

        outcomes = apply_staff_edit(staff_edit, decisions, progress=progress, workers=2)
        assert [(o.node_id, o.status) for o in outcomes] == [(i, APPLIED) for i in sorted(texts)]
        assert seen == sorted(texts)
        assert {reload_content(i) for i in texts} == {NOTE}
        assert StaffEditItem.objects.filter(staff_edit=staff_edit).count() == len(texts)

        outcomes = revert_staff_edit(staff_edit, workers=2)
        assert sorted((o.node_id, o.status) for o in outcomes) == [
            (i, REVERTED) for i in sorted(texts)
        ]
        assert {i: reload_content(i) for i in texts} == texts
        assert not ContentNode.objects.filter(staff_edit_item__isnull=False).exists()


def test_revert_leaves_text_the_author_changed(staff_edit, annotations_factory):
    _, node = annotations_factory("TextBlock", "<p>Licensed text.</p>")
    apply_staff_edit(staff_edit, decisions_for("content", node.resource.content))
    node = reload(node)
    item_id = node.staff_edit_item_id
    rewritten = set_text(node, "<p>The author's own summary.</p>")

    [outcome] = revert_staff_edit(staff_edit, node_id=node.id)

    node = reload(node)
    assert outcome.status == CHANGED_SINCE_EDIT
    assert node.resource.content == rewritten
    assert node.staff_edit_item_id == item_id


def test_dry_run_changes_nothing(staff_edit, annotations_factory):
    _, node = annotations_factory("TextBlock", ANNOTATED)
    original = node.resource.content

    [outcome] = apply_staff_edit(staff_edit, decisions_for("content", original), dry_run=True)

    node = reload(node)
    assert (outcome.status, outcome.item_id) == (WOULD_APPLY, None)
    assert node.resource.content == original
    assert node.annotations.count() == 2
    assert node.staff_edit_item is None
    assert StaffEditItem.objects.count() == 0


def test_all_casebook_states_and_both_sides_of_a_draft(staff_edit, full_casebook_parts_with_draft):
    casebook, _, node, *_ = full_casebook_parts_with_draft
    draft = casebook.draft
    draft_node = draft.contents.get(ordinals=[1, 1])
    assert draft_node.resource_id != node.resource_id
    original = node.resource.content
    assert draft_node.resource.content == original

    outcomes = apply_staff_edit(staff_edit, decisions_for("content", original))

    assert sorted((o.node_id, o.casebook_state) for o in outcomes) == sorted(
        [(node.id, "Revising"), (draft_node.id, "Draft")]
    )
    assert summarize(outcomes) == [(APPLIED, "Draft", 1), (APPLIED, "Revising", 1)]
    assert reload(node).resource.content == NOTE
    assert reload(draft_node).resource.content == NOTE

    # merging the draft moves the draft's node into the published casebook, and the
    # node that was published into the previous version; both keep their items
    published_item = reload(node).staff_edit_item
    draft_item = reload(draft_node).staff_edit_item
    assert published_item != draft_item
    draft.merge_draft()
    now_published = casebook.contents.get(ordinals=[1, 1])
    assert now_published.id == draft_node.id
    assert now_published.resource.content == NOTE
    assert now_published.staff_edit_item == draft_item
    assert reload(node).casebook_id == draft.id
    assert reload(node).staff_edit_item == published_item

    # the casebook's editor can see either item's prior version after the merge
    [owner] = casebook.collaborators.all()
    assert draft_item.prior_version_visible_to(owner)
    assert published_item.prior_version_visible_to(owner)


def test_draft_made_after_the_edit_shares_the_item(staff_edit, full_casebook_parts):
    casebook, _, node, *_ = full_casebook_parts
    original = node.resource.content
    apply_staff_edit(staff_edit, decisions_for("content", original))
    item = reload(node).staff_edit_item

    draft = casebook.make_draft()
    draft_node = draft.contents.get(ordinals=[1, 1])
    assert draft_node.staff_edit_item == item
    assert draft_node.resource.content == NOTE

    # reverting the item restores every node that still holds the replacement
    outcomes = revert_item(item.id)

    assert sorted((o.status, o.node_id) for o in outcomes) == sorted(
        [(REVERTED, node.id), (REVERTED, draft_node.id)]
    )
    assert reload(node).resource.content == original
    assert reload(draft_node).resource.content == original
    assert reload(draft_node).staff_edit_item is None


def test_prior_version_visibility(
    staff_edit, full_casebook_parts, user_factory, admin_user_factory
):
    casebook, _, node, *_ = full_casebook_parts
    [owner] = casebook.collaborators.all()
    apply_staff_edit(staff_edit, decisions_for("content", node.resource.content))
    item = reload(node).staff_edit_item

    # someone who clones the casebook gets the replacement and the pointer to the
    # item, but is not shown what the item replaced
    cloner = user_factory()
    clone = casebook.clone(current_user=cloner)
    cloned_node = clone.contents.get(ordinals=[1, 1])
    assert cloned_node.resource.content == NOTE
    assert cloned_node.staff_edit_item == item
    assert clone.editable_by(cloner)

    assert item.prior_version_visible_to(owner)
    assert item.prior_version_visible_to(admin_user_factory())
    assert not item.prior_version_visible_to(cloner)
    assert not item.prior_version_visible_to(user_factory())
    assert not item.prior_version_visible_to(AnonymousUser())

    # a collaborator who can view but not edit is not shown it either
    viewer = user_factory()
    casebook.add_collaborator(viewer, can_edit=False)
    assert not item.prior_version_visible_to(viewer)


def test_item_outlives_its_node_and_casebook(staff_edit, full_casebook_parts):
    casebook, _, node, *_ = full_casebook_parts
    [owner] = casebook.collaborators.all()
    original = node.resource.content
    apply_staff_edit(staff_edit, decisions_for("content", original))
    item = reload(node).staff_edit_item

    reload(node).delete()
    item.refresh_from_db()
    assert item.before["content"] == original
    assert item.prior_version_visible_to(owner)
    assert revert_item(item.id) == []

    casebook.delete()
    item.refresh_from_db()
    assert not item.prior_version_visible_to(owner)


def test_shared_text_block_is_skipped(staff_edit, full_casebook_parts, resource_factory):
    casebook, _, node, *_ = full_casebook_parts
    original = node.resource.content
    other = resource_factory(
        casebook=casebook,
        ordinals=[2, 1],
        resource_type="TextBlock",
        resource=node.resource,
    )

    outcomes = apply_staff_edit(staff_edit, decisions_for("content", original))

    assert sorted((o.status, o.node_id) for o in outcomes) == sorted(
        [(SHARED_TEXT_BLOCK, node.id), (SHARED_TEXT_BLOCK, other.id)]
    )
    assert reload(node).resource.content == original
    assert StaffEditItem.objects.count() == 0


def test_legal_documents_are_never_matched(staff_edit, full_casebook_parts):
    _, _, text_node, case_node, *_ = full_casebook_parts
    assert case_node.resource_type == "LegalDocument"
    shared_text = case_node.resource.content
    set_text(text_node, shared_text)
    decisions = decisions_for("content", reload(text_node).resource.content)
    assert sha256_hex(case_node.resource.content) in decisions.content

    assert find_target_node_ids(decisions) == [text_node.id]
    apply_staff_edit(staff_edit, decisions)

    assert reload(case_node).resource.content == shared_text
    assert reload(case_node).staff_edit_item is None


def test_write_report(staff_edit, annotations_factory, tmp_path):
    casebook, node = annotations_factory("TextBlock", ANNOTATED)
    outcomes = apply_staff_edit(staff_edit, decisions_for("content", node.resource.content))
    path = tmp_path / "report.csv"

    write_report(outcomes, path)

    item_id = reload(node).staff_edit_item_id
    assert path.read_text().splitlines() == [
        "status,node_id,casebook_id,casebook_state,ordinals,fields,item_id",
        f"applied,{node.id},{casebook.id},Public,1.1,content,{item_id}",
    ]


@pytest.mark.parametrize(
    "row, message",
    [
        ("not json", "line 1: not valid JSON"),
        ("[]", "line 1: expected a JSON object"),
        ({"field": "title"}, 'line 1: "field" must be one of'),
        (
            {"field": "headnote", "sha256": "ab" * 32, "replacement": "", "annotations": "keep"},
            "unexpected keys",
        ),
        ({"field": "headnote", "sha256": "AB" * 32, "replacement": ""}, "64 lowercase hex"),
        ({"field": "headnote", "sha256": sha256_hex(""), "replacement": "x"}, "empty text"),
        ({"field": "headnote", "sha256": "ab" * 32}, '"replacement" must be a string'),
        ({"field": "content", "sha256": "ab" * 32, "replacement": ""}, '"annotations" must be'),
    ],
)
def test_load_decisions_rejects_bad_rows(row, message):
    line = row if isinstance(row, str) else json.dumps(row)
    with pytest.raises(ValueError, match=message):
        load_decisions([line])


# The notice of edit on node pages, and the page that shows the prior version.

NOTICE = "Edited by H2O staff on"
MESSAGE = "This text was replaced with links to the source."
PRIOR_LINK = "See the previous version"
# what the casebook's editors see in place of NOTICE once the node has changed again
EDITOR_NOTE = "H2O staff edited an earlier version of this block."


def prior_version_url(node):
    return reverse("staff_edit_prior_version", args=[node.casebook, node])


def test_notice_for_readers_and_editors(client, staff_edited_resource, other_user, admin_user):
    node = staff_edited_resource
    url = node.get_absolute_url()

    # readers are told about the edit, and are not offered the prior version
    for reader in (None, other_user):
        check_response(
            client.get(url, as_user=reader),
            content_includes=[NOTICE, MESSAGE, "https://example.com/about-this-edit"],
            content_excludes=[PRIOR_LINK, "Earlier headnote"],
        )

    for editor in (node.testing_editor, admin_user):
        check_response(
            client.get(url, as_user=editor),
            content_includes=[NOTICE, MESSAGE, PRIOR_LINK, prior_version_url(node)],
        )


def test_no_notice_on_a_node_staff_have_not_edited(client, full_casebook):
    node = full_casebook.resources.first()
    response = client.get(node.get_absolute_url(), as_user=full_casebook.testing_editor)
    check_response(response, content_excludes=[NOTICE, PRIOR_LINK])


def test_notice_on_edit_and_annotate_pages(client, staff_edited_resource):
    node = staff_edited_resource
    casebook = node.casebook
    casebook.state = "Fresh"
    casebook.save()
    editor = casebook.testing_editor

    for name in ("edit_resource", "annotate_resource"):
        check_response(
            client.get(reverse(name, args=[casebook, node]), as_user=editor),
            content_includes=[NOTICE, MESSAGE, prior_version_url(node)],
        )


def test_notice_on_section_page(client, staff_edit, full_casebook_parts):
    casebook, section, *_ = full_casebook_parts
    section.headnote = "<p>Licensed headnote</p>"
    section.save()
    apply_staff_edit(staff_edit, decisions_for("headnote", section.headnote))
    section = reload(section)

    check_response(
        client.get(section.get_absolute_url()),
        content_includes=[NOTICE, "This text was removed."],
        content_excludes=[PRIOR_LINK, "Licensed headnote"],
    )
    check_response(
        client.get(section.get_absolute_url(), as_user=casebook.testing_editor),
        content_includes=[NOTICE, prior_version_url(section)],
    )
    check_response(
        client.get(prior_version_url(section), as_user=casebook.testing_editor),
        content_includes=["Headnote before the edit", "Licensed headnote"],
        content_excludes=["Text before the edit", "Annotations before the edit"],
    )


def test_prior_version_page(client, staff_edited_resource, other_user, admin_user):
    node = staff_edited_resource
    url = prior_version_url(node)

    for editor in (node.testing_editor, admin_user):
        check_response(
            client.get(url, as_user=editor),
            content_includes=[
                "Headnote before the edit",
                "Earlier headnote.",
                "Text before the edit",
                "Earlier text of the block. It ran on.",
                "Annotations before the edit",
                "removed with it",
                "Highlight</span>: <q>Earlier</q>",
                "Note</span>: <q>It ran</q>",
                "Compare § 2",
                MESSAGE,
                node.get_absolute_url(),
            ],
            content_excludes=["Read this text at the source", "Replacement headnote"],
        )

    check_response(client.get(url, as_user=other_user), status_code=403)
    response = client.get(url)
    check_response(response, status_code=302)
    assert response.url.startswith(reverse("login"))


def test_prior_version_page_is_404_without_a_staff_edit(client, full_casebook):
    node = full_casebook.resources.first()
    response = client.get(prior_version_url(node), as_user=full_casebook.testing_editor)
    assert response.status_code == 404


def test_prior_version_context_lists_annotations_with_their_passages(staff_edited_resource):
    context = prior_version_context(staff_edited_resource.staff_edit_item)

    assert context["has_content"] and context["has_headnote"]
    assert context["annotations_deleted"]
    assert context["annotations"] == [
        {"kind_label": "Highlight", "passage": "Earlier", "content": ""},
        {"kind_label": "Note", "passage": "It ran", "content": "Compare § 2"},
    ]


def test_prior_version_context_for_kept_annotations(staff_edit, annotations_factory):
    casebook, node = annotations_factory("TextBlock", ANNOTATED)
    original = node.resource.content
    apply_staff_edit(
        staff_edit,
        decisions_for(
            "content", original, original.replace("text § 1", "text"), annotations="keep"
        ),
    )

    context = prior_version_context(reload(node).staff_edit_item)

    assert not context["annotations_deleted"] and not context["has_headnote"]
    assert [(a["kind_label"], a["passage"]) for a in context["annotations"]] == [
        ("Highlight", "Licensed"),
        ("Note", "It runs"),
    ]


def test_clone_shows_the_notice_but_not_the_prior_version(
    client, staff_edited_resource, user_factory
):
    cloner = user_factory()
    clone = staff_edited_resource.casebook.clone(current_user=cloner)
    cloned_node = clone.contents.get(ordinals=staff_edited_resource.ordinals)
    assert clone.editable_by(cloner)

    check_response(
        client.get(reverse("edit_resource", args=[clone, cloned_node]), as_user=cloner),
        content_includes=[NOTICE, MESSAGE],
        content_excludes=[PRIOR_LINK],
    )
    check_response(client.get(prior_version_url(cloned_node), as_user=cloner), status_code=403)

    # the editor of the original casebook cannot reach it through the clone, which
    # is private to the cloner, and still can through the original
    editor = staff_edited_resource.testing_editor
    check_response(client.get(prior_version_url(cloned_node), as_user=editor), status_code=403)
    check_response(client.get(prior_version_url(staff_edited_resource), as_user=editor))


def test_draft_shows_the_prior_version_to_its_editors(client, staff_edited_resource, other_user):
    casebook = staff_edited_resource.casebook
    editor = casebook.testing_editor
    draft = casebook.make_draft()
    draft_node = draft.contents.get(ordinals=staff_edited_resource.ordinals)

    check_response(
        client.get(reverse("edit_resource", args=[draft, draft_node]), as_user=editor),
        content_includes=[NOTICE, prior_version_url(draft_node)],
    )
    check_response(
        client.get(prior_version_url(draft_node), as_user=editor),
        content_includes=["Earlier text of the block."],
    )
    check_response(client.get(prior_version_url(draft_node), as_user=other_user), status_code=403)


def test_reverted_node_has_no_notice_or_prior_version(client, staff_edited_resource):
    node = staff_edited_resource
    editor = node.testing_editor
    revert_staff_edit(node.staff_edit_item.staff_edit)

    check_response(
        client.get(node.get_absolute_url(), as_user=editor),
        content_includes=["Earlier headnote."],
        content_excludes=[NOTICE, PRIOR_LINK],
    )
    assert client.get(prior_version_url(node), as_user=editor).status_code == 404


def test_node_changed_after_the_edit_keeps_its_editor_note_when_the_edit_is_reverted(
    client, staff_edited_resource
):
    node = staff_edited_resource
    editor = node.testing_editor
    set_text(node, "<p>The author wrote this after the edit.</p>")
    [outcome] = revert_staff_edit(node.staff_edit_item.staff_edit)
    assert outcome.status == CHANGED_SINCE_EDIT

    check_response(
        client.get(node.get_absolute_url(), as_user=editor),
        content_includes=[EDITOR_NOTE, "edited since", prior_version_url(node)],
        content_excludes=[NOTICE],
    )
    check_response(
        client.get(prior_version_url(node), as_user=editor),
        content_includes=[
            "This page has been edited since.",
            "H2O staff reversed the edit on",
            "Earlier text of the block.",
        ],
    )


def test_copyright_notice_makes_no_claim_about_excerpts(client, staff_edited_resource):
    response = client.get(staff_edited_resource.get_absolute_url())
    check_response(
        response,
        content_includes=["Creative Commons licensed</a>", "for sharing and re-use."],
        content_excludes=["American Law Institute", "reproduced with permission", "exception"],
    )


# The casebook's change history.


def staff_edit_log(casebook):
    return list(
        CasebookEditLog.objects.filter(casebook=casebook, change="StaffEdit").values_list(
            "content_id", flat=True
        )
    )


def test_staff_edit_is_in_the_casebook_history_until_reverted(client, staff_edited_resource):
    node = staff_edited_resource
    casebook = node.casebook
    history_url = reverse("casebook_history", args=[casebook])
    assert staff_edit_log(casebook) == [node.id]

    check_response(
        client.get(history_url),
        content_includes=[
            "H2O staff edited 1 section: Example edit",
            '<a href="https://example.com/about-this-edit">more information</a>',
            f'<a href="{node.get_absolute_url()}">{node.title}</a>',
        ],
    )
    # a staff edit is not counted as the author updating the casebook
    assert casebook.last_updated is None

    revert_staff_edit(node.staff_edit_item.staff_edit)

    assert staff_edit_log(casebook) == []
    check_response(client.get(history_url), content_excludes=["H2O staff edited"])


def test_history_has_one_entry_for_a_staff_edit_with_its_nodes_in_book_order(
    client, staff_edit, full_casebook_parts
):
    casebook, section, *_ = full_casebook_parts
    resources = list(casebook.contents.filter(resource_type="TextBlock").order_by("ordinals"))
    assert len(resources) > 1
    # edited last to first, so that the order of the log is not the order of the book
    for node in reversed([*resources, section]):
        node.headnote = f"<p>Licensed headnote {node.id}</p>"
        node.save()
        apply_staff_edit(staff_edit, decisions_for("headnote", node.headnote))
    # a staff edit whose node no longer points at it, and an author's change on the same day
    unlinked = casebook.contents.exclude(staff_edit_item__isnull=False).order_by("ordinals").first()
    CasebookEditLog.objects.create(casebook=casebook, content=unlinked, change="StaffEdit")
    CasebookEditLog.objects.create(casebook=casebook, content=section, change="Edited")
    edited = sorted([*resources, section], key=lambda node: node.ordinals)

    [today, *_] = casebook.grouped_edit_log
    [entry] = [e for e in today if not isinstance(e, CasebookEditLog)]
    assert entry.staff_edit == staff_edit
    assert [node.id for node in entry.nodes] == [node.id for node in edited]
    assert {(e.change, e.content_id) for e in today if isinstance(e, CasebookEditLog)} >= {
        ("StaffEdit", unlinked.id),
        ("Edited", section.id),
    }

    response = client.get(reverse("casebook_history", args=[casebook]))
    page = response.content.decode()
    assert page.count("H2O staff edited") == 2
    assert f"H2O staff edited {len(edited)} sections: License ended" in page
    assert f"H2O staff edited <a href='{unlinked.get_absolute_url()}'>{unlinked.title}</a>" in page
    links = [page.index(f'<a href="{node.get_absolute_url()}">') for node in edited]
    assert links == sorted(links)
    for node in edited:
        assert f'<span class="staff-edit-history-ordinal">{node.ordinal_string()}</span>' in page


def test_each_side_of_a_draft_gets_a_history_entry(staff_edit, full_casebook_parts_with_draft):
    casebook, _, node, *_ = full_casebook_parts_with_draft
    draft = casebook.draft
    draft_node = draft.contents.get(ordinals=node.ordinals)
    assert node.resource.content == draft_node.resource.content

    apply_staff_edit(staff_edit, decisions_for("content", node.resource.content))

    assert staff_edit_log(casebook) == [node.id]
    assert staff_edit_log(draft) == [draft_node.id]

    # both sides hold the same replacement, so merging adds no "Edited" entry
    draft.merge_draft()
    assert not CasebookEditLog.objects.filter(casebook=casebook, change="Edited").exists()


# Listing candidate text for a decision file.


def test_collect_candidates_groups_nodes_by_text(full_casebook_parts_factory, tmp_path):
    public, _, public_node, *_ = full_casebook_parts_factory()
    private, private_section, private_node, *_ = full_casebook_parts_factory(
        state=Casebook.LifeCycle.PRIVATELY_EDITING.value
    )
    shared_text = set_text(public_node, "<p>Restatement text of three words.</p>")
    assert set_text(private_node, shared_text) == shared_text
    for node, title in ((public_node, "Restatement § 1"), (private_node, "RESTATEMENT (2d) § 1")):
        node.title = title
        node.save()
    private_section.title = "Restatement materials"
    private_section.headnote = "<p>A headnote.</p>"
    private_section.save()

    nodes = select_nodes(title_regex="^restatement")
    assert set(nodes.values_list("id", flat=True)) == {
        public_node.id,
        private_node.id,
        private_section.id,
    }
    rows = collect_candidates(nodes)

    assert rows == [
        {
            "field": "content",
            "sha256": sha256_hex(shared_text),
            "nodes": 2,
            "casebook_states": {"Fresh": 1, "Public": 1},
            "titles": ["Restatement § 1", "RESTATEMENT (2d) § 1"],
            "example_node_id": min(public_node.id, private_node.id),
            "words": 5,
            "text": shared_text,
        },
        {
            "field": "headnote",
            "sha256": sha256_hex(private_section.headnote),
            "nodes": 1,
            "casebook_states": {"Fresh": 1},
            "titles": ["Restatement materials"],
            "example_node_id": private_section.id,
            "words": 2,
            "text": private_section.headnote,
        },
    ]

    # a row's field and hash are what a decision names
    decisions = decisions_for(rows[0]["field"], shared_text)
    assert rows[0]["sha256"] in decisions.content
    assert find_target_node_ids(decisions) == sorted([public_node.id, private_node.id])

    path = tmp_path / "candidates.jsonl"
    write_candidates(rows, path)
    assert [json.loads(line) for line in path.read_text().splitlines()] == rows


def test_select_nodes_by_id_or_title(full_casebook_parts):
    _, section, first, second, *_ = full_casebook_parts
    second.title = "Model Penal Code § 2.02"
    second.save()

    selected = select_nodes(title_regex=r"model penal code", node_ids=[first.id])

    assert set(selected.values_list("id", flat=True)) == {first.id, second.id}
    with pytest.raises(ValueError, match="title regex, node ids"):
        select_nodes()


# The admin.


def test_admin_pages(client, admin_user, other_user, staff_edited_resource):
    node = staff_edited_resource
    item = node.staff_edit_item
    staff_edit = item.staff_edit
    edit_url = reverse("admin:main_staffedit_change", args=[staff_edit.id])
    item_url = reverse("admin:main_staffedititem_change", args=[item.id])

    check_response(
        client.get(reverse("admin:main_staffedit_changelist"), as_user=admin_user),
        content_includes=[staff_edit.slug],
    )
    check_response(
        client.get(edit_url, as_user=admin_user),
        content_includes=[staff_edit.public_message, "1 node edited"],
    )
    check_response(
        client.get(reverse("admin:main_staffedititem_changelist"), as_user=admin_user),
        content_includes=["content, headnote"],
    )
    check_response(
        client.get(item_url, as_user=admin_user),
        content_includes=[
            "Earlier text of the block.",
            "Read this text at the source.",
            reverse("admin:main_contentnode_change", args=[node.id]),
            reverse("admin:main_casebook_change", args=[node.casebook_id]),
        ],
    )
    check_response(
        client.get(reverse("admin:main_contentnode_change", args=[node.id]), as_user=admin_user),
        content_includes=[item_url],
    )
    assert client.get(item_url, as_user=other_user).status_code == 302


def test_admin_can_reword_a_staff_edit_and_cannot_change_an_item(
    client, admin_user, staff_edited_resource
):
    item = staff_edited_resource.staff_edit_item
    staff_edit = item.staff_edit

    response = client.post(
        reverse("admin:main_staffedit_change", args=[staff_edit.id]),
        {"title": "Reworded", "public_message": "A clearer explanation.", "help_url": ""},
        as_user=admin_user,
    )
    check_response(response, status_code=302)
    staff_edit.refresh_from_db()
    assert (staff_edit.title, staff_edit.public_message, staff_edit.help_url) == (
        "Reworded",
        "A clearer explanation.",
        "",
    )
    assert staff_edit.slug == "example-edit"

    item_url = reverse("admin:main_staffedititem_change", args=[item.id])
    assert client.post(item_url, {"casebook_state": "x"}, as_user=admin_user).status_code == 403
    for name in ("main_staffedit_add", "main_staffedititem_add"):
        assert client.get(reverse(f"admin:{name}"), as_user=admin_user).status_code == 403
    for name, obj in (("main_staffedit_delete", staff_edit), ("main_staffedititem_delete", item)):
        url = reverse(f"admin:{name}", args=[obj.id])
        assert client.post(url, {"post": "yes"}, as_user=admin_user).status_code == 403
    assert StaffEditItem.objects.filter(pk=item.pk).exists()


def test_admin_item_page_when_its_node_and_casebook_are_gone(
    client, admin_user, staff_edited_resource
):
    item = staff_edited_resource.staff_edit_item
    staff_edited_resource.casebook.delete()
    assert not ContentNode.objects.filter(pk=item.node_id).exists()

    check_response(
        client.get(reverse("admin:main_staffedititem_change", args=[item.id]), as_user=admin_user),
        content_includes=[
            f"{item.node_id} (deleted)",
            f"{item.casebook_id} (deleted)",
            "Earlier text of the block.",
        ],
    )


# What happens to a staff edit once the author edits the block again.


def original_text(node):
    return node.staff_edit_item.before["content"]


def test_block_the_author_edits_again_is_the_authors(client, staff_edited_resource, other_user):
    node = staff_edited_resource
    editor = node.testing_editor
    assert node.staff_edit_state() == "held"

    set_text(node, "<p>The author's own summary of the section.</p>")
    node = reload(node)

    assert node.staff_edit_state() == "changed"
    # readers are told nothing: the text is not staff's
    for reader in (None, other_user):
        check_response(
            client.get(node.get_absolute_url(), as_user=reader),
            content_includes=["The author&#x27;s own summary"],
            content_excludes=[NOTICE, EDITOR_NOTE, MESSAGE, PRIOR_LINK],
        )
    # the casebook's editors keep the record and the way back to the earlier text
    check_response(
        client.get(node.get_absolute_url(), as_user=editor),
        content_includes=[EDITOR_NOTE, MESSAGE, "edited since", prior_version_url(node)],
        content_excludes=[NOTICE],
    )
    check_response(
        client.get(prior_version_url(node), as_user=editor),
        content_includes=["Earlier text of the block.", "This page has been edited since."],
        content_excludes=["H2O staff reversed"],
    )
    # the event stays in the casebook's history
    assert staff_edit_log(node.casebook) == [node.id]


def test_changing_only_one_edited_field_ends_the_notice(client, staff_edited_resource):
    node = staff_edited_resource
    node.headnote = "<p>The author's new headnote.</p>"
    node.save()

    assert reload(node).staff_edit_state() == "changed"
    check_response(client.get(node.get_absolute_url()), content_excludes=[NOTICE, EDITOR_NOTE])


def test_text_the_author_puts_back_is_not_edited_again(client, staff_edited_resource):
    node = staff_edited_resource
    item = node.staff_edit_item
    staff_edit = item.staff_edit
    original = original_text(node)
    decisions = decisions_for("content", original)

    # the author decides the use is fair and puts the text and headnote back
    assert set_text(node, original) == original
    node.headnote = item.before["headnote"]
    node.save()
    node = reload(node)
    assert node.staff_edit_state() == "restored"
    assert find_target_node_ids(decisions) == [node.id]

    [dry] = apply_staff_edit(staff_edit, decisions, dry_run=True)
    [outcome] = apply_staff_edit(staff_edit, decisions)

    assert dry.status == outcome.status == ALREADY_EDITED
    node = reload(node)
    assert node.resource.content == original
    assert node.staff_edit_item == item
    assert StaffEditItem.objects.count() == 1
    check_response(client.get(node.get_absolute_url()), content_excludes=[NOTICE, EDITOR_NOTE])
    check_response(
        client.get(node.get_absolute_url(), as_user=node.testing_editor),
        content_includes=[EDITOR_NOTE, "holds the earlier version again"],
    )

    # a draft made from it, and a clone of it, carry the same exemption
    draft = node.casebook.make_draft()
    clone = node.casebook.clone(current_user=node.testing_editor)
    outcomes = apply_staff_edit(staff_edit, decisions)
    assert sorted(o.casebook_id for o in outcomes) == sorted([node.casebook_id, draft.id, clone.id])
    assert {o.status for o in outcomes} == {ALREADY_EDITED}

    # a different staff edit is a different occasion, and does apply
    other_edit = StaffEdit.objects.create(slug="another", title="Another", public_message="Why.")
    outcomes = apply_staff_edit(other_edit, decisions)
    assert {o.status for o in outcomes} == {APPLIED}
    assert reload(node).staff_edit_item.staff_edit == other_edit


def test_restoring_one_node_keeps_it_exempt(client, staff_edited_resource):
    node = staff_edited_resource
    item = node.staff_edit_item
    staff_edit = item.staff_edit
    original = original_text(node)
    decisions = decisions_for("content", original)

    [outcome] = revert_staff_edit(staff_edit, node_id=node.id)

    node = reload(node)
    assert outcome.status == REVERTED
    assert node.resource.content == original
    assert annotation_values(node) == [
        ("highlight", None, 0, 7),
        ("note", "Compare § 2", 27, 33),
    ]
    assert node.staff_edit_item == item
    assert node.staff_edit_state() == "restored"
    assert staff_edit_log(node.casebook) == []
    check_response(client.get(node.get_absolute_url()), content_excludes=[NOTICE, EDITOR_NOTE])
    check_response(
        client.get(prior_version_url(node), as_user=node.testing_editor),
        content_includes=["This page holds this version again: H2O staff restored it on"],
    )

    # neither a later run nor undoing the whole edit touches it
    [outcome] = apply_staff_edit(staff_edit, decisions)
    assert outcome.status == ALREADY_EDITED
    [outcome] = revert_staff_edit(staff_edit)
    assert outcome.status == CHANGED_SINCE_EDIT
    node = reload(node)
    assert (node.resource.content, node.staff_edit_item) == (original, item)


def test_restoring_a_node_by_the_id_of_a_later_copy(staff_edited_resource):
    node = staff_edited_resource
    item = node.staff_edit_item
    draft = node.casebook.make_draft()
    draft_node = draft.contents.get(ordinals=node.ordinals)
    assert draft_node.staff_edit_item == item and draft_node.id != item.node_id

    outcomes = revert_staff_edit(item.staff_edit, node_id=draft_node.id)

    assert sorted((o.status, o.node_id) for o in outcomes) == sorted(
        [(REVERTED, node.id), (REVERTED, draft_node.id)]
    )
    assert reload(draft_node).resource.content == original_text(draft_node)
    assert reload(draft_node).staff_edit_item == item


def test_admin_item_page_says_where_each_node_stands(client, admin_user, staff_edited_resource):
    node = staff_edited_resource
    item_url = reverse("admin:main_staffedititem_change", args=[node.staff_edit_item_id])

    check_response(
        client.get(item_url, as_user=admin_user), content_includes=["(as staff left it)"]
    )
    set_text(node, "<p>Rewritten.</p>")
    check_response(client.get(item_url, as_user=admin_user), content_includes=["(edited since)"])


#
# the casebook's editors hide the notice from readers
#

HIDE_BUTTON = "Hide this note from readers"
HIDE_ALL_BUTTON = "Hide all such notes in this casebook"
SHOW_BUTTON = "Show this note to readers"
HIDDEN_NOTE = "H2O staff edited this block. The note is hidden from readers."


def notice_url(node):
    return reverse("staff_edit_notice", args=[node.casebook, node])


def test_editors_hide_the_notice_in_a_draft_and_readers_stop_seeing_it_on_publish(
    client, staff_edited_resource, other_user
):
    node = staff_edited_resource
    casebook = node.casebook
    editor = node.testing_editor
    staff_edit = node.staff_edit_item.staff_edit

    # on the published casebook the editor is pointed at Revise and offered no button
    check_response(
        client.get(node.get_absolute_url(), as_user=editor),
        content_includes=[NOTICE, "To hide this note from readers, revise the casebook."],
        content_excludes=[HIDE_BUTTON],
    )
    check_response(client.get(node.get_absolute_url()), content_excludes=["revise the casebook"])
    response = client.post(notice_url(node), {"hidden": "true", "scope": "node"}, as_user=editor)
    assert response.status_code == 403

    draft = casebook.make_draft()
    draft_node = draft.contents.get(ordinals=node.ordinals)
    check_response(
        client.get(draft_node.get_edit_or_absolute_url(editing=True), as_user=editor),
        content_includes=[NOTICE, HIDE_BUTTON, HIDE_ALL_BUTTON, notice_url(draft_node)],
    )
    response = client.post(
        notice_url(draft_node), {"hidden": "true", "scope": "node"}, as_user=editor
    )
    assert response.status_code == 302
    assert response.url == draft_node.get_edit_or_absolute_url(editing=True)
    assert reload(draft_node).staff_edit_notice_hidden
    check_response(
        client.get(draft_node.get_edit_or_absolute_url(editing=True), as_user=editor),
        content_includes=[HIDDEN_NOTE, MESSAGE, SHOW_BUTTON, prior_version_url(draft_node)],
        content_excludes=[NOTICE, HIDE_BUTTON],
    )

    # readers of the published casebook are still told, until the draft is published
    assert not reload(node).staff_edit_notice_hidden
    check_response(client.get(node.get_absolute_url()), content_includes=[NOTICE])

    draft.merge_draft()
    published = casebook.contents.get(ordinals=node.ordinals)
    assert published.staff_edit_notice_hidden and published.staff_edit_state() == "held"
    for reader in (None, other_user):
        check_response(
            client.get(published.get_absolute_url(), as_user=reader),
            content_includes=["Read this text at the source."],
            content_excludes=[NOTICE, HIDDEN_NOTE, MESSAGE, PRIOR_LINK],
        )
    check_response(
        client.get(published.get_absolute_url(), as_user=editor),
        content_includes=[
            HIDDEN_NOTE,
            MESSAGE,
            prior_version_url(published),
            "To show this note to readers, revise the casebook.",
        ],
        content_excludes=[NOTICE, SHOW_BUTTON],
    )

    # hiding the notice changes nothing else: the node is still the staff edit's,
    # the prior version is still there, and the event is still in the history
    check_response(
        client.get(prior_version_url(published), as_user=editor),
        content_includes=["Earlier text of the block."],
    )
    # (the retired copy of the node is in the casebook's previous save)
    outcomes = apply_staff_edit(staff_edit, decisions_for("content", published.resource.content))
    assert {o.status for o in outcomes} == {ALREADY_EDITED}
    assert StaffEditItem.objects.filter(staff_edit=staff_edit).count() == 1
    assert len(staff_edit_log(casebook)) == 1


def test_hide_and_show_all_notes_in_a_casebook(client, staff_edit, full_casebook_parts):
    casebook, section, *_ = full_casebook_parts
    sections = [section, casebook.contents.filter(resource_id=None).exclude(pk=section.pk)[0]]
    for edited in sections:
        edited.headnote = "<p>Licensed text in a section headnote.</p>"
        edited.save()
    apply_staff_edit(staff_edit, decisions_for("headnote", sections[0].headnote))
    untouched = casebook.resources.first()
    editor = casebook.testing_editor

    draft = casebook.make_draft()
    first, second = (draft.contents.get(ordinals=s.ordinals) for s in sections)
    assert first.staff_edit_item_id and second.staff_edit_item_id

    def hidden():
        return set(
            draft.contents.filter(staff_edit_notice_hidden=True).values_list("id", flat=True)
        )

    response = client.post(
        notice_url(first), {"hidden": "true", "scope": "casebook"}, as_user=editor
    )
    assert response.status_code == 302 and response.url == first.get_edit_url()
    assert hidden() == {first.id, second.id}
    assert not casebook.contents.filter(staff_edit_notice_hidden=True).exists()
    assert first.history.first().history_change_reason == "Staff edit notice hidden from readers"
    check_response(
        client.get(second.get_edit_url(), as_user=editor),
        content_includes=[HIDDEN_NOTE, "Show all such notes in this casebook"],
        content_excludes=[NOTICE],
    )

    client.post(notice_url(second), {"hidden": "false", "scope": "node"}, as_user=editor)
    assert hidden() == {first.id}
    client.post(notice_url(second), {"hidden": "false", "scope": "casebook"}, as_user=editor)
    assert hidden() == set()

    # a node staff have not edited has no notice to hide
    draft_untouched = draft.contents.get(ordinals=untouched.ordinals)
    client.post(notice_url(draft_untouched), {"hidden": "true", "scope": "node"}, as_user=editor)
    assert hidden() == set()


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"hidden": "true"},
        {"hidden": "yes", "scope": "node"},
        {"hidden": "true", "scope": "all"},
    ],
)
def test_notice_view_rejects_other_values(client, staff_edited_resource, data):
    draft = staff_edited_resource.casebook.make_draft()
    draft_node = draft.contents.get(ordinals=staff_edited_resource.ordinals)
    response = client.post(notice_url(draft_node), data, as_user=draft.testing_editor)
    assert response.status_code == 400
    assert not reload(draft_node).staff_edit_notice_hidden


def test_clone_inherits_a_hidden_notice_and_its_owner_can_show_it(
    client, staff_edited_resource, user_factory
):
    node = staff_edited_resource
    assert set_notice_hidden(ContentNode.objects.filter(pk=node.pk), True) == 1
    cloner = user_factory()
    clone = node.casebook.clone(current_user=cloner)
    cloned_node = clone.contents.get(ordinals=node.ordinals)
    assert cloned_node.staff_edit_notice_hidden

    check_response(
        client.get(reverse("edit_resource", args=[clone, cloned_node]), as_user=cloner),
        content_includes=[HIDDEN_NOTE, MESSAGE, SHOW_BUTTON],
        content_excludes=[NOTICE, PRIOR_LINK],
    )
    response = client.post(
        notice_url(cloned_node), {"hidden": "false", "scope": "node"}, as_user=cloner
    )
    assert response.status_code == 302
    assert not reload(cloned_node).staff_edit_notice_hidden
    assert reload(node).staff_edit_notice_hidden
    # the original's editor has no say over the clone
    response = client.post(
        notice_url(cloned_node), {"hidden": "true", "scope": "node"}, as_user=node.testing_editor
    )
    assert response.status_code == 403


def test_hidden_notice_does_not_carry_over_to_another_staff_edit_or_past_a_revert(
    staff_edited_resource,
):
    node = staff_edited_resource
    first_edit = node.staff_edit_item.staff_edit
    set_notice_hidden(ContentNode.objects.filter(pk=node.pk), True)

    # a later staff edit of the same block is a new notice
    second_edit = StaffEdit.objects.create(slug="second", title="Second", public_message="Again.")
    [outcome] = apply_staff_edit(
        second_edit, decisions_for("content", node.resource.content, annotations="keep")
    )
    node = reload(node)
    assert outcome.status == APPLIED
    assert node.staff_edit_item.staff_edit == second_edit
    assert not node.staff_edit_notice_hidden

    set_notice_hidden(ContentNode.objects.filter(pk=node.pk), True)
    revert_staff_edit(second_edit)
    node = reload(node)
    assert node.staff_edit_item is None and not node.staff_edit_notice_hidden
    assert first_edit.items.count() == 1


def test_admin_item_page_says_when_editors_have_hidden_the_notice(
    client, admin_user, staff_edited_resource
):
    node = staff_edited_resource
    set_notice_hidden(ContentNode.objects.filter(pk=node.pk), True)
    check_response(
        client.get(
            reverse("admin:main_staffedititem_change", args=[node.staff_edit_item_id]),
            as_user=admin_user,
        ),
        content_includes=["its editors have hidden the notice from readers"],
    )
