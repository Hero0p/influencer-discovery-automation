"""The dashboard API, the search plan behind the Discover button, and its report. No network calls."""

import pytest

from outreach import dashboard, db, discovery
from tests.helpers import NICHE, make_creator, make_video

PLAN_NICHE = {"discovery": {"queries": ["day in my life vlog", "slow living vlog"], "search_orders": ["relevance", "date"]}}


def test_search_plan_repeats_each_query_per_order():
    plan = discovery.search_plan(PLAN_NICHE)
    assert plan == [
        ("day in my life vlog", "day in my life vlog", "relevance"),
        ("slow living vlog", "slow living vlog", "relevance"),
        ("day in my life vlog [order: date]", "day in my life vlog", "date"),
        ("slow living vlog [order: date]", "slow living vlog", "date"),
    ]


def test_search_plan_without_orders_keeps_the_original_searches():
    niche = {"discovery": {"queries": ["weekend vlog"]}}
    assert discovery.search_plan(niche) == [("weekend vlog", "weekend vlog", "relevance")]


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setattr(db.connect, "__defaults__", (path,))  # every db.connect() opens the test database
    conn = db.connect()
    video = make_video(description="long raw text")
    shortlisted = make_creator(channel_id="UC_pass", status="PASS", email="hello@test.example",
                               reasons=["PASS | Followers: fine"], send_to="private-inbox@example.org",
                               recent_videos=[video, video, video])
    rejected = make_creator(channel_id="UC_fail", name="Big Channel", followers=2_000_000, status="FAIL",
                            reasons=["FAIL | Followers: 2,000,000 is outside the range", "INFO | not evaluated"])
    for creator in (shortlisted, rejected):
        db.add_creator(conn, creator["channel_id"], found_by=creator["found_by"])
        db.save_creator(conn, creator["channel_id"], **{k: v for k, v in creator.items() if k != "channel_id"})
    conn.close()
    return dashboard.app.test_client()


def test_list_has_summary_and_the_first_failed_check(client):
    data = client.get("/api/influencers").get_json()
    assert data["summary"]["discovered"] == 2
    assert data["summary"]["shortlisted"] == 1
    assert data["summary"]["with_email"] == 1
    rows = {row["channel_id"]: row for row in data["influencers"]}
    assert rows["UC_fail"]["failed_check"] == "Followers"
    assert rows["UC_pass"]["failed_check"] is None


def test_detail_hides_the_demo_inbox_and_video_descriptions(client):
    creator = client.get("/api/influencers/UC_pass").get_json()
    assert creator["email"] == "hello@test.example"
    assert "send_to" not in creator
    assert "description" not in creator["recent_videos"][0]
    assert creator["recent_videos"][0]["engagement"] == 6.0  # (50 likes + 10 comments) / 1000 views


def test_unknown_creator_and_unknown_file_are_404(client):
    assert client.get("/api/influencers/UC_missing").status_code == 404
    assert client.get("/download/outreach.db").status_code == 404


def test_page_is_served_from_the_same_app(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b"Discover more influencers" in response.data


def test_report_says_when_new_influencers_are_shortlisted():
    new = [make_creator(channel_id="UC_new", name="New Creator", status="PASS")]
    report = dashboard.describe_new_creators(new, ["weekend vlog"], NICHE["filters"], [], 5)
    assert report["kind"] == "success"
    assert report["headline"] == "1 new influencer found and shortlisted"
    assert report["new_ids"] == ["UC_new"]
    assert "Shortlisted: New Creator." in report["details"]


def test_report_says_when_nothing_new_was_found():
    report = dashboard.describe_new_creators([], ["weekend vlog"], NICHE["filters"], [], 0)
    assert report["kind"] == "info"
    assert report["headline"].startswith("No new influencers found")
    assert report["new_ids"] == []
