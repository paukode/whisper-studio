"""The list of skills the model sees has a budget set by its context window."""

from server.chat.tool_index import build_deferred_index
from server.skills import (
    SKILL_ENTRY_CAP,
    SKILL_LISTING_FALLBACK_CHARS,
    SKILL_LISTING_HEADER,
    SKILL_MIN_SHARE,
    build_skill_listing,
    skill_listing_budget,
    skill_listing_window,
)


def _skill(name: str, words: int = 60) -> dict:
    return {"name": name, "description": " ".join(["describes"] * words)}


def _entries(listing: str) -> dict[str, str]:
    lines = listing[len(SKILL_LISTING_HEADER) :].split("\n")
    return {line[2:].split(":", 1)[0]: line for line in lines}


def test_budget_is_one_percent_of_the_window_in_characters():
    assert skill_listing_budget(200_000) == 8_000
    assert skill_listing_budget(1_000_000) == 5 * skill_listing_budget(200_000)
    assert skill_listing_budget(None) == SKILL_LISTING_FALLBACK_CHARS
    assert skill_listing_budget(0) == SKILL_LISTING_FALLBACK_CHARS


def test_the_window_lookup_never_raises(monkeypatch):
    def _no_window(_key):
        raise ValueError("not installed")

    monkeypatch.setattr("server.chat.engine.windows.context_window", _no_window)
    assert skill_listing_window("demo-model") is None
    assert skill_listing_budget(skill_listing_window("demo-model")) == SKILL_LISTING_FALLBACK_CHARS


def test_every_entry_is_capped_even_when_the_budget_has_room():
    listing = build_skill_listing(
        [_skill("demo_one", 200)], window_tokens=1_000_000, bundled=frozenset()
    )
    [entry] = _entries(listing).values()
    assert len(entry) == SKILL_ENTRY_CAP
    assert entry.startswith("- demo_one: describes")


def test_no_skills_means_no_block():
    assert build_skill_listing([], window_tokens=200_000, bundled=frozenset()) == ""


def test_over_budget_bundled_keep_their_entry_and_the_others_share_equally():
    bundled = [_skill("bundled_a"), _skill("bundled_b")]
    others = [_skill(f"imported_{i:02d}") for i in range(40)]
    window = 100_000  # a budget of 4,000 characters
    budget = skill_listing_budget(window)
    listing = build_skill_listing(
        bundled + others, window_tokens=window, bundled=frozenset({"bundled_a", "bundled_b"})
    )
    entries = _entries(listing)

    full = _entries(build_skill_listing(bundled, window_tokens=1_000_000, bundled=frozenset()))
    for name in ("bundled_a", "bundled_b"):
        assert entries[name] == full[name]

    lengths = {len(entries[s["name"]]) for s in others}
    assert len(lengths) == 1, "the other skills share the remainder equally"
    assert SKILL_MIN_SHARE <= lengths.pop() < len(full["bundled_a"])
    assert len(listing) - len(SKILL_LISTING_HEADER) <= budget
    assert list(entries) == sorted(entries), "sorted, so the cached block is stable"


def test_a_share_too_small_to_say_anything_lists_names_only():
    others = [_skill(f"imported_{i:03d}") for i in range(200)]
    listing = build_skill_listing(others, window_tokens=25_000, bundled=frozenset())
    entries = _entries(listing)
    assert all(entries[s["name"]] == f"- {s['name']}" for s in others)


def test_deferred_skills_are_listed_in_their_own_block(monkeypatch):
    import server.skills as skills

    monkeypatch.setattr(skills, "SKILLS", {"demo_skill": {"name": "demo_skill"}})
    monkeypatch.setattr(skills, "bundled_skill_names", lambda: frozenset())
    deferred = [
        {"name": "demo_skill", "description": "Writes a demo. Use it for demos."},
        {"name": "demo_tool", "description": "Reads a demo."},
    ]
    index = build_deferred_index(deferred, window_tokens=200_000)
    tools_block, skills_block = index.split("\n\n" + SKILL_LISTING_HEADER)

    assert "demo_tool" in tools_block and "demo_skill" not in tools_block
    assert skills_block == "- demo_skill: Writes a demo. Use it for demos."
    assert index.count("demo_skill") == 1, "a skill is listed once"
