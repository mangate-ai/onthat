import math
import random
import re
import time

import pytest

from onthat import words
from onthat.words import MAX_GOAL_WORDS, MAX_PATTERNS, query_words, refused, scores


@pytest.fixture(autouse=True)
def fresh_pattern_checks():
    """Each test checks its patterns afresh. Pattern checks are cached by the patterns alone,
    so one test's answer, or a monkeypatched parser's, would otherwise reach a later test on
    the same worker, and pass or fail with the order the workers happen to pick."""
    words._plan_entries.cache_clear()
    yield
    words._plan_entries.cache_clear()


TEXTS = [
    "Rotate the API keys",
    "Keyboard shortcuts",
    "A key decision",
    "Sign-in page",
    "OAuth login",
]
REPEATS = "repeats such as * + {n} are not allowed"
LOOKS = "lookarounds, backreferences and conditionals are not allowed"


def hits(pattern):
    return [i for i, s in enumerate(scores(TEXTS, [pattern])) if s]


def test_patterns_run_as_written_ignoring_case():
    assert hits(r"keys?\b") == [0, 2]
    assert hits(r"\bkey") == [0, 1, 2]
    assert hits("auth|login|sign.?in") == [3, 4]
    assert hits("OAUTH") == [4]
    assert scores(["עדכון שלום"], ["שלום"]) == pytest.approx([math.log(1 + 0.5 / 1.5)])


def test_scores_weigh_rarer_patterns_more_and_give_zero_without_a_match():
    grid, cache = math.log(1 + 1.5 / 2.5), math.log(1 + 2.5 / 1.5)
    got = scores(["Grid cache", "grid", "Retry webhooks"], ["grid", "cache"])
    assert got == pytest.approx([grid + cache, grid, 0.0])
    assert scores([], ["grid"]) == [] and scores(["grid"], []) == [0.0]


def test_search_patterns_replace_the_goals_words_in_order_once_each_ten_at_most():
    search = ["auth", "sign.?in", "auth", " ", "CI"]
    assert query_words("Add Google sign-in", search) == ["auth", "sign.?in", "CI"]
    assert query_words("Add Google sign-in", "auth|login") == ["auth|login"]
    many = [f"word{n:02}" for n in range(12)]
    assert query_words("x", many) == many[:MAX_PATTERNS]
    assert [r["reason"] for r in refused(many)] == ["more than 10 patterns"] * 2
    # the cap counts usable patterns: refused ones don't use a place
    assert query_words("x", ["[", "(a+)+", *many]) == many[:MAX_PATTERNS]
    goal_patterns = [r"\bretry", r"\bfailed", r"\bwebhooks"]
    assert query_words("retry failed webhooks", "") == goal_patterns
    assert query_words("retry failed webhooks", None) == goal_patterns
    assert query_words("retry webhooks", ["(a+)+", "["]) == [r"\bretry", r"\bwebhooks"]
    goal = " ".join(f"goalword{n:03}" for n in range(100))
    assert MAX_GOAL_WORDS == 30 and len(query_words(goal, "")) == 30


@pytest.mark.parametrize(
    "pattern, reason",
    [
        ("(a+)+", REPEATS),
        ("auth.*token", REPEATS),
        ("[a-z]+ing", REPEATS),
        ("a{2}", REPEATS),
        (r"(a)\1", LOOKS),
        ("(?=a)b", LOOKS),
        ("(a)?(?(1)b|c)", LOOKS),
        (".?" * 6 + "x", "too many alternatives"),
        ("(ab|cd)" * 6, "too many alternatives"),
        ("[", "not a valid pattern"),
        ("a{99999999999}", "not a valid pattern"),
        ("x?", "matches every text"),
        ("(|a)", "matches every text"),
        ("^", "matches every text"),
        ("((a+)+$){0}x", REPEATS),
    ],
)
def test_patterns_that_could_run_long_or_break_are_refused_with_a_reason(pattern, reason):
    assert refused([pattern]) == [{"pattern": pattern, "reason": reason}]
    assert query_words("x", [pattern]) == []  # the goal "x" has no word to stand in


HANGING = [  # each of these runs for seconds to forever in Python's regex engine
    "(a+)+$",
    "(a*)*$",
    "(a|a)+$",
    "(a|aa)+$",
    "(?:a+)+$",
    "((a+))+$",
    r"(\w+)*$",
    "(.*)*$",
    "(.*a){20}$",
    "(a+){2,}$",
    "(x+x+)+y",
    r"(\d+)+$",
    "([a-z]+)*$",
    "(a?){25}a{25}",
    "(a+[^])])*$",
    "(?#[)(a+)+$",
    "(?x)(a+) +$",
    "(?x)(a+#)\n)+$",
    "(a+){,}$",
    "(a{,})+$",
    "(a+)(?#)+$",
    "(a)?(?(1)a+|b)+$",
    "(?x)(.+) +zzz",
    ".?" * 20 + ".{20}zzz",
    "a?" * 20 + "a{20}b",
    ".{0,99}.{0,99}.{0,99}x",
    ".*.*x",
    "(a|aa)" * 16 + "b",
    ".*a.*b",
    "(?P<x>a+)(?P=x)+$",
    r".*\bkey.*\bvault",
]


@pytest.mark.parametrize("pattern", HANGING)
def test_every_known_hanging_pattern_is_refused(pattern):
    assert refused([pattern]) and query_words("x", [pattern]) == []


@pytest.mark.parametrize(
    "pattern",
    [
        "keys?",
        r"\bkey\b",
        "auth|login|sign.?in|oauth",
        "(auth|login)? page",
        "ENG-45",
        r"c\+\+",
        "(?i)grid",
        "שלום",
        "sign.in",
        "[a-z]ing",
        "colou?r",
        "(?x) auth | login",
        "[^])]x",
        "a{0,1}b",
    ],
)
def test_ordinary_patterns_are_used_as_written(pattern):
    assert refused([pattern]) == [] and query_words("x", [pattern]) == [pattern]


WORST_TEXTS = ["a" * 1400 + "!", "ab" * 700 + "!", "aab" * 466, ("a" * 60 + " ") * 23, "b" * 1400]


def _cpu_seconds(rx, text):
    start = time.thread_time()
    rx.search(text)
    return time.thread_time() - start


def test_any_pattern_the_check_lets_through_stays_fast_on_worst_case_texts():
    rng = random.Random(99)  # fixed: the same patterns every run
    atoms = ["a", "aa", "aaa", ".", "..", "[ab]", "[^b]", r"\b", r"\w", r"\s", "b", "ab", "(?i)a"]

    def piece(depth=0):
        if depth < 3 and rng.random() < 0.25:
            alts = "|".join(piece(depth + 1) for _ in range(rng.randint(2, 4)))
            return rng.choice(["(", "(?:"]) + alts + ")" + rng.choice(["", "?"])
        return rng.choice(atoms) + rng.choice(["", "", "?"])

    patterns = ["".join(piece() for _ in range(rng.randint(1, 16)))[:100] for _ in range(3000)]
    patterns.append(".?" * 5 + "." * 89 + "z")  # 32 routes, then a long plain tail, 95 chars
    patterns.append(".?" * 5 + r"\B" * 44 + "x")  # 32 routes and a chain of zero-width tests
    allowed = [p for p in patterns if not refused([p])]
    assert len(allowed) > 500  # the attack really exercises the allowed shapes
    for p in allowed:
        rx = re.compile(p, re.IGNORECASE)
        for text in WORST_TEXTS:
            best = min(_cpu_seconds(rx, text) for _ in range(3))  # CPU time: load can't flake it
            assert best < 0.05, p


def test_without_pythons_pattern_parser_only_plain_words_run(monkeypatch):
    monkeypatch.setattr("onthat.words._parser", None)
    assert query_words("x", ["auth", "keys?", "sign-in"]) == ["auth", "sign-in"]
    assert refused(["keys?"]) == [{"pattern": "keys?", "reason": "not supported here"}]


def test_only_the_first_twenty_entries_are_examined_and_long_ones_are_echoed_cut():
    many = [f"word{n:02}" for n in range(25)]
    got = refused(many)
    assert [r["reason"] for r in got[:10]] == ["more than 10 patterns"] * 10
    assert got[-1] == {"pattern": "…", "reason": "5 more patterns not checked"} and len(got) == 11
    assert query_words("x", many) == many[:MAX_PATTERNS]
    assert refused(["y" * 150]) == [
        {"pattern": "y" * 100 + "…", "reason": "longer than 100 characters"}
    ]


def test_a_parser_that_changes_shape_degrades_instead_of_crashing(monkeypatch):
    def boom(items):
        raise TypeError("new shape")

    monkeypatch.setattr("onthat.words._routes", boom)
    assert refused(["keys?"]) == [{"pattern": "keys?", "reason": "not supported here"}]
    assert refused(["x" * 101])[0]["reason"].startswith("longer")


def test_a_pattern_over_its_time_is_dropped_and_recorded(monkeypatch):
    monkeypatch.setattr("onthat.words.PATTERN_SECONDS", -1.0)  # every pattern runs over
    slow = []
    assert scores(["grid", "cache"], ["grid"], slow) == [0.0, 0.0] and slow == ["grid"]
    assert scores(["grid"], ["grid"], slow) == [0.0] and slow == ["grid"]  # skipped, not again
