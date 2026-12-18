from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from main.models import LiveSettings

pytestmark = pytest.mark.django_db

MESSAGE = (
    '<strong>Notice:</strong> Something changed. <a href="mailto:info@example.edu">Ask us</a>.'
)


def banner_shown(client, **kwargs):
    response = client.get(reverse("index"), **kwargs)
    assert response.status_code == 200
    return 'class="announcement-banner"' in response.content.decode()


def test_no_banner_until_a_message_is_set(client, user):
    assert not banner_shown(client)
    LiveSettings(prevent_exports=True).save()
    assert not banner_shown(client)
    assert not banner_shown(client, as_user=user)


def test_banner_is_shown_to_everyone_with_its_markup(client, user):
    LiveSettings(banner_message=MESSAGE).save()

    response = client.get(reverse("index"))
    assert MESSAGE in response.content.decode()
    assert banner_shown(client, as_user=user)


def test_banner_message_is_sanitized(client):
    LiveSettings(banner_message=MESSAGE + "<script>alert(1)</script>").save()

    stored = LiveSettings.load().banner_message
    assert MESSAGE in stored
    assert "<script" not in stored
    assert "<script>alert" not in client.get(reverse("index")).content.decode()


@pytest.mark.parametrize("days_from_today, shown", [(-1, False), (0, True), (30, True)])
def test_banner_ends_after_its_end_date(client, days_from_today, shown):
    end_date = timezone.now().date() + timedelta(days=days_from_today)
    LiveSettings(banner_message=MESSAGE, banner_end_date=end_date).save()

    assert banner_shown(client) is shown


def test_banner_for_signed_in_users_only(client, user):
    LiveSettings(banner_message=MESSAGE, banner_signed_in_only=True).save()

    assert not banner_shown(client)
    assert banner_shown(client, as_user=user)


def test_counting_an_export_leaves_the_other_settings_as_they_are(db):
    # no row yet: counting an export creates one
    assert not LiveSettings.export_is_rate_limited()
    assert LiveSettings.objects.count() == 1

    # an export that read the settings before staff changed them
    stale = LiveSettings.load()
    current = LiveSettings.load()
    current.banner_message = MESSAGE
    current.prevent_exports = True
    current.save()
    stale.export_average_rate = 5
    stale.save(update_fields=["export_average_rate", "export_last_minute_updated"])

    assert not LiveSettings.export_is_rate_limited()
    settings = LiveSettings.load()
    assert settings.banner_message == MESSAGE
    assert settings.prevent_exports
    assert settings.export_average_rate >= 1


def test_staff_set_the_banner_in_the_admin(client, admin_user):
    LiveSettings().save()
    url = reverse("admin:main_livesettings_change", args=[LiveSettings.load().pk])

    response = client.post(
        url,
        {
            "export_average_rate": 0,
            "export_last_minute_updated": 0,
            "banner_message": MESSAGE,
            "banner_end_date": "2027-03-31",
            "banner_signed_in_only": "on",
        },
        as_user=admin_user,
    )

    assert response.status_code == 302
    settings = LiveSettings.load()
    assert settings.banner_message == MESSAGE
    assert str(settings.banner_end_date) == "2027-03-31"
    assert settings.banner_signed_in_only
