"""Stage 1 (discover) and stage 2 (measure): find channels and collect their real numbers."""

from datetime import datetime, timedelta, timezone

from outreach import db, filtering, metrics, youtube


def search_plan(niche):
    """Every search the pipeline can run, as (label, query, order) tuples.

    Each query in niche.yaml is searched once per order in `search_orders`:
    "relevance" returns the best matches, "date" the newest uploads, which
    surfaces smaller channels. The label is what the `searches` table stores.
    Relevance searches keep the plain query as their label, so searches made
    before orders existed are still recognised as done.
    """
    search = niche["discovery"]
    plan = []
    for order in search.get("search_orders", ["relevance"]):
        for query in search["queries"]:
            label = query if order == "relevance" else f"{query} [order: {order}]"
            plan.append((label, query, order))
    return plan


def pending_searches(settings, conn):
    """The searches from the plan that have not been run yet."""
    return [search for search in search_plan(settings.niche) if not db.search_done(conn, search[0])]


def discover(settings, conn, max_searches=None):
    """Run the searches not run yet (at most `max_searches`) and store the channels that posted the videos.

    Returns the labels of the searches that were run.
    """
    search = settings.niche["discovery"]
    since = datetime.now(timezone.utc) - timedelta(days=search["published_within_days"])
    published_after = since.strftime("%Y-%m-%dT%H:%M:%SZ")

    done = []
    for label, query, order in pending_searches(settings, conn)[:max_searches]:
        try:
            videos = youtube.search_videos(
                settings.youtube_api_key,
                query,
                published_after,
                language=search.get("relevance_language", ""),
                region=search.get("region_code", ""),
                duration=search.get("video_duration", ""),
                order=order,
            )
        except youtube.QuotaExceeded:
            print("  YouTube search quota is used up for today. Run 'discover' again tomorrow for the remaining queries.")
            break
        for video in videos:
            db.add_creator(conn, video["channel_id"], found_by=label)
        db.log_search(conn, label, len(videos))
        done.append(label)
        print(f"  searched '{label}': {len(videos)} videos")

    fetch_channel_details(settings, conn)
    return done


def fetch_channel_details(settings, conn):
    """Fill in name, subscribers, description and so on for channels that are still bare IDs."""
    new_ids = [creator["channel_id"] for creator in db.get_creators(conn, "name IS NULL")]
    for start in range(0, len(new_ids), 50):
        batch = new_ids[start:start + 50]
        channels = youtube.get_channels(settings.youtube_api_key, batch)
        for channel in channels:
            db.save_creator(conn, channel.pop("channel_id"), **channel)
    # Channels the API did not return (deleted or suspended) are dropped.
    for creator in db.get_creators(conn, "name IS NULL"):
        db.delete_creator(conn, creator["channel_id"])

    total = len(db.get_creators(conn))
    print(f"  discover: {total} channels stored ({len(new_ids)} new)")


def measure(settings, conn, limit=None):
    """Fetch the latest videos of every channel inside the follower range and compute engagement.

    Channels outside the range are skipped: they fail the filter anyway, and
    skipping them saves two API calls per channel.
    """
    rules = settings.niche["filters"]
    todo = [
        creator
        for creator in db.get_creators(conn, "name IS NOT NULL AND measured_at IS NULL")
        if filtering.check_followers(creator, rules)[0]
    ][:limit]

    for done, creator in enumerate(todo, start=1):
        videos = youtube.get_recent_videos(settings.youtube_api_key, creator["uploads_playlist"])
        db.save_creator(
            conn,
            creator["channel_id"],
            recent_videos=videos,
            measured_at=db.now(),
            **metrics.summarise(videos),
        )
        if done % 25 == 0:
            print(f"  measured {done}/{len(todo)} channels")
    print(f"  measure: {len(todo)} channels measured")
