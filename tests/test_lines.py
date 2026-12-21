from onthat.lines import IN_FLIGHT, best_in_flight


def effort(line, details="", last_active="2026-10-05", files=()):
    """A line of work in flight as onthat_check's project view holds it."""
    return {"line": line, "details": details, "last_active": last_active,
            "repo": "acme/mobile", "who": "Dana", "id": line, "files": list(files)}  # fmt: skip


def test_only_matching_work_in_flight_is_listed_best_first_with_the_counts():
    mobile = [effort("Cache grid thumbnails"), effort("Fix login")]
    view = [
        {"project": "Mobile app", "efforts": mobile},
        {"project": "Billing", "efforts": [effort("Retry webhooks", "Cache the retry state.")]},
        {"project": None, "efforts": [effort("Tidy up", files=["src/onthat/packs.py"])]},
    ]
    listed, matched, total = best_in_flight(view, ["cache", "thumbnails"])
    assert [(p["project"], [e["line"] for e in p["efforts"]]) for p in listed] == [
        ("Mobile app", ["Cache grid thumbnails"]),
        ("Billing", ["Retry webhooks"]),
    ]
    assert (matched, total) == (2, 4)
    assert best_in_flight(view, ["packs"])[1:] == (1, 4)  # a line's files count too
    assert best_in_flight(view, ["zebra"]) == ([], 0, 4)
    assert best_in_flight([], ["cache"]) == ([], 0, 0)


def test_at_most_ten_entries_newest_first_among_equal_matches():
    efforts = [effort(f"Cache step {n:02}", last_active=f"2026-10-{n:02}") for n in range(1, 13)]
    view = [{"project": "Mobile app", "efforts": efforts}]
    listed, matched, total = best_in_flight(view, ["cache"])
    lines = [e["line"] for p in listed for e in p["efforts"]]
    assert lines == [f"Cache step {n:02}" for n in range(12, 2, -1)]
    assert (matched, total, IN_FLIGHT) == (12, 12, 10)


def test_one_idf_pool_across_projects():
    view = [
        {"project": "Mobile app", "efforts": [effort("Cache grid")]},
        {
            "project": "Billing",
            "efforts": [
                effort(x)
                for x in (
                    "Cache thumbnails",
                    "Retry webhooks",
                    "Tidy logs",
                    "Write docs",
                    "Fix login",
                )
            ],
        },
    ]
    listed, matched, total = best_in_flight(view, ["cache", "grid"])
    assert [e["line"] for p in listed for e in p["efforts"]] == ["Cache grid", "Cache thumbnails"]
    assert (matched, total) == (2, 6)


def test_groups_follow_their_best_match_and_unnamed_entries_stay_apart():
    view = [
        {"project": "Docs site", "efforts": [effort("Cache step")]},
        {"project": "Mobile app", "efforts": [effort("Cache grid")]},
        {"project": None, "efforts": [effort("Cache one")]},
        {"project": None, "efforts": [effort("Cache two")]},
    ]
    listed, _, _ = best_in_flight(view, ["cache", "grid"])
    assert [p["project"] for p in listed][:2] == ["Mobile app", "Docs site"]
    unnamed = [[e["line"] for e in p["efforts"]] for p in listed if p["project"] is None]
    assert unnamed == [["Cache one"], ["Cache two"]]
