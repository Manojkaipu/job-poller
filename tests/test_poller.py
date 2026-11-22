"""The run loop end to end with fake boards: baseline, diffing, failures, pruning, config."""
import textwrap

import pytest

from jobpoller import poller
from jobpoller.ats import Job, Partial
from jobpoller.filters import Filters
from jobpoller.http import FetchError
from jobpoller.poller import Company, Config, load_config, run
from jobpoller.state import State, now


def j(i, title="ML Engineer", location="San Francisco, CA"):
    return Job("Acme", str(i), title, f"https://x/{i}", location=location)


class Boards:
    """Stand-in for FETCHERS: what each board returns on the next run."""

    def __init__(self):
        self.jobs = {}

    def fetch(self, slug, company):
        r = self.jobs[slug]
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def setup(tmp_path, monkeypatch):
    boards = Boards()
    monkeypatch.setitem(poller.FETCHERS, "fake", boards.fetch)
    cfg = Config(filters=Filters(include=["ml engineer"], exclude=["senior"]),
                 companies=[Company("Acme", "fake", "acme")], state_file=str(tmp_path / "seen.json"),
                 alert_after_failures=2)
    return boards, cfg


def cycle(cfg):
    state = State(cfg.state_file)
    report = run(cfg, state, log=lambda *a: None)
    state.save()
    return report


def test_first_run_is_a_silent_baseline_then_only_new_postings_alert(setup):
    boards, cfg = setup
    boards.jobs["acme"] = [j(1), j(2)]
    r = cycle(cfg)
    assert r.new == [] and r.baselined == {"Acme": 2}

    boards.jobs["acme"] = [j(1), j(2), j(3), j(4, "Senior ML Engineer"), j(5, "Recruiter"), j(6, location="Berlin, Germany")]
    r = cycle(cfg)
    assert [x.id for x in r.new] == ["3"]  # 4-6 are new but filtered out

    r = cycle(cfg)
    assert r.new == []  # nothing reported twice


def test_new_but_old_postings_are_not_alerted(setup):
    boards, cfg = setup
    cfg.filters = Filters(include=["ml engineer"], max_age_hours=24)
    boards.jobs["acme"] = [j(1)]
    cycle(cfg)
    reopened = Job("Acme", "2", "ML Engineer", "https://x/2", location="Austin, TX", posted="2025-01-10T00:00:00Z")
    today = Job("Acme", "3", "ML Engineer", "https://x/3", location="Austin, TX", posted=now()[:19] + "Z")
    undated = Job("Acme", "4", "ML Engineer", "https://x/4", location="Austin, TX")
    boards.jobs["acme"] = [j(1), reopened, today, undated]
    assert sorted(x.id for x in cycle(cfg).new) == ["3", "4"]


def test_filtered_out_postings_stay_known_when_filters_change(setup):
    boards, cfg = setup
    boards.jobs["acme"] = [j(1)]
    cycle(cfg)
    boards.jobs["acme"] = [j(1), j(2, "Recruiter")]
    cycle(cfg)
    cfg.filters = Filters()  # widen the filters: the recruiter post isn't new any more
    assert cycle(cfg).new == []


def test_failed_fetch_keeps_postings_and_flags_after_threshold(setup):
    boards, cfg = setup
    boards.jobs["acme"] = [j(1), j(2)]
    cycle(cfg)
    boards.jobs["acme"] = FetchError("HTTP 404", 404)  # gone: alert_after_failures (2 here)
    r1 = cycle(cfg)
    assert r1.problems == [] and not r1.alert_problems
    r2 = cycle(cfg)
    assert len(r2.problems) == 1 and r2.alert_problems  # threshold crossed: email once
    r3 = cycle(cfg)
    assert len(r3.problems) == 1 and not r3.alert_problems  # still listed, but no email on its own

    boards.jobs["acme"] = [j(1), j(2), j(3)]
    r = cycle(cfg)
    assert [x.id for x in r.new] == ["3"]  # 1 and 2 weren't forgotten during the outage


def test_outage_errors_wait_longer_before_alerting(setup):
    # Workday's Oct 17 maintenance served HTML instead of JSON for ~10 hours; that's not a dead board.
    boards, cfg = setup
    cfg.alert_after_outage = 4
    boards.jobs["acme"] = [j(1)]
    cycle(cfg)
    boards.jobs["acme"] = FetchError("not JSON from https://x (maintenance page, or the board moved?)")
    reports = [cycle(cfg) for _ in range(4)]
    assert [bool(r.problems) for r in reports] == [False, False, False, True]
    assert reports[-1].alert_problems


def test_same_failure_on_many_boards_of_one_ats_is_one_line(setup):
    boards, cfg = setup
    cfg.alert_after_outage = cfg.alert_after_failures = 1
    cfg.companies = [Company(n, "fake", n.lower()) for n in ("A", "B", "C")] + [Company("D", "fake", "d")]
    for s in ("a", "b", "c"):
        boards.jobs[s] = FetchError(f"not JSON from https://{s}.example/jobs (maintenance page, or the board moved?)")
    boards.jobs["d"] = FetchError("HTTP 404 from https://d.example/jobs", 404)
    r = cycle(cfg)
    assert len(r.problems) == 2 and r.alert_problems
    assert r.problems[0].startswith("fake: 3 boards failing for 1+ runs, and no board on fake worked") and "(A, B, C)" in r.problems[0]
    assert r.problems[1] == "D (fake:d): failing for 1 runs: HTTP 404 from https://d.example/jobs"


def test_a_board_that_failed_on_its_first_run_still_baselines(setup):
    boards, cfg = setup
    boards.jobs["acme"] = FetchError("HTTP 404")
    cycle(cfg)
    boards.jobs["acme"] = [j(1)]
    assert cycle(cfg).baselined == {"Acme": 1}


def test_empty_board_is_flagged(setup):
    boards, cfg = setup
    boards.jobs["acme"] = [j(i) for i in range(6)]
    cycle(cfg)
    boards.jobs["acme"] = []
    assert "0 postings, had 6" in cycle(cfg).problems[0]


def test_unexpected_parser_error_is_contained(setup):
    boards, cfg = setup
    boards.jobs["acme"] = KeyError("jobs")
    r = cycle(cfg)
    assert r.fetched[0].error == "KeyError: 'jobs'"


def test_duplicate_ids_on_a_board_are_collapsed(setup):
    boards, cfg = setup
    boards.jobs["acme"] = [j(1), j(1, location="New York, NY")]
    assert len(cycle(cfg).fetched[0].jobs) == 1


def test_partial_board_only_reports_postings_newer_than_its_first_run(setup):
    boards, cfg = setup
    today = now()[:10]
    old = Job("Acme", "old", "ML Engineer", "https://x/old", location="Austin, TX", posted="2020-01-01")
    fresh = Job("Acme", "new", "ML Engineer", "https://x/new", location="Austin, TX", posted=today)
    undated = Job("Acme", "undated", "ML Engineer", "https://x/u", location="Austin, TX")
    boards.jobs["acme"] = Partial([j(1)])
    cycle(cfg)
    # an older posting slides into the window as newer ones close; it must not be "new"
    boards.jobs["acme"] = Partial([fresh, old, undated])
    assert [x.id for x in cycle(cfg).new] == ["new"]


def test_prune_forgets_old_postings_and_removed_boards(tmp_path):
    s = State(str(tmp_path / "s.json"))
    s.jobs = {"a:x": {"old": ["2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00"],
                      "live": ["2026-01-01T00:00:00+00:00", "2026-03-01T00:00:00+00:00"]},
              "b:gone": {"1": ["2026-03-01T00:00:00+00:00", "2026-03-01T00:00:00+00:00"]}}
    s.boards = {"a:x": {}, "b:gone": {}}
    assert s.prune("2026-03-01T00:00:00+00:00", keep_boards={"a:x"}) == 2
    assert list(s.jobs) == ["a:x"] and list(s.jobs["a:x"]) == ["live"] and "b:gone" not in s.boards


def test_load_config(tmp_path):
    (tmp_path / "config.toml").write_text(textwrap.dedent("""
        [settings]
        state_file = "state/seen.json"
        [filters]
        include = ["ml engineer"]
        us_only = false
    """))
    (tmp_path / "companies.toml").write_text(textwrap.dedent("""
        [[company]]
        name = "Acme"
        ats = "greenhouse"
        slug = "acme"
    """))
    cfg = load_config(str(tmp_path / "config.toml"))
    assert cfg.companies == [Company("Acme", "greenhouse", "acme")]
    assert cfg.state_file == str(tmp_path / "state" / "seen.json")
    assert cfg.filters.us_only is False


def test_companies_can_come_from_several_files(tmp_path):
    (tmp_path / "config.toml").write_text('[settings]\ncompanies_file = ["a.toml", "b.toml"]\n')
    (tmp_path / "a.toml").write_text('[[company]]\nname="A"\nats="lever"\nslug="a"\n')
    (tmp_path / "b.toml").write_text('[[company]]\nname="B"\nats="ashby"\nslug="b"\n')
    assert [c.name for c in load_config(str(tmp_path / "config.toml")).companies] == ["A", "B"]
    (tmp_path / "b.toml").write_text('[[company]]\nname="A again"\nats="lever"\nslug="a"\n')
    with pytest.raises(ValueError, match="listed twice"):  # duplicates across files are caught too
        load_config(str(tmp_path / "config.toml"))


def test_config_rejects_unknown_ats_and_duplicates(tmp_path):
    (tmp_path / "config.toml").write_text("")
    (tmp_path / "companies.toml").write_text('[[company]]\nname="A"\nats="taleo"\nslug="a"\n')
    with pytest.raises(ValueError, match="unknown ats"):
        load_config(str(tmp_path / "config.toml"))
    (tmp_path / "companies.toml").write_text('[[company]]\nname="A"\nats="lever"\nslug="a"\n' * 2)
    with pytest.raises(ValueError, match="listed twice"):
        load_config(str(tmp_path / "config.toml"))
    (tmp_path / "companies.toml").write_text('[[company]]\nname="A"\nats="lever"\nslug="a"\nsearch=["x"]\n')
    with pytest.raises(ValueError, match="only supported for workday"):
        load_config(str(tmp_path / "config.toml"))


def test_search_terms_reach_the_workday_fetcher(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setitem(poller.FETCHERS, "workday", lambda slug, company, search=(): seen.update(search=search) or [])
    poller.fetch_one(Company("W", "workday", "w.wd5.myworkdayjobs.com/X", ("software engineer",)))
    assert seen["search"] == ("software engineer",)


def test_facets_reach_the_workday_fetcher_and_only_workday_takes_them(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setitem(poller.FETCHERS, "workday", lambda slug, company, facets=None: seen.update(facets=facets) or [])
    poller.fetch_one(Company("W", "workday", "w.wd5.myworkdayjobs.com/X", facets={"jobFamilyGroup": ["a1"]}))
    assert seen["facets"] == {"jobFamilyGroup": ["a1"]}
    (tmp_path / "config.toml").write_text("")
    (tmp_path / "companies.toml").write_text('[[company]]\nname="A"\nats="lever"\nslug="a"\nfacets={x=["1"]}\n')
    with pytest.raises(ValueError, match="only supported for workday"):
        load_config(str(tmp_path / "config.toml"))


def test_profile_gets_base_matches_plus_its_extras_and_its_excludes_only_hit_extras(setup):
    import dataclasses
    from jobpoller.poller import Profile
    boards, cfg = setup
    cfg.filters = Filters(include=["ml engineer"], exclude=["senior"])
    cfg.profiles = [Profile("robotics", "MAIL_TO_ROBOTICS", cfg.filters,
                            dataclasses.replace(cfg.filters, include=["robotics"], exclude=["senior", "operator"]))]
    boards.jobs["acme"] = [j(1)]
    cycle(cfg)
    boards.jobs["acme"] = [j(1), j(2), j(3, "Robotics Engineer"), j(4, "Robotics Operator"),
                           j(5, "Senior Robotics Engineer"), j(6, "ML Engineer, Operator Tools")]
    r = cycle(cfg)
    assert sorted(x.id for x in r.new) == ["2", "6"]
    # 6 is a base match, so the profile's "operator" exclude doesn't touch it; 4 came in only via "robotics"
    assert sorted(x.id for x in r.profile_new["robotics"]) == ["2", "3", "6"]


def test_profiles_load_from_config(tmp_path):
    (tmp_path / "config.toml").write_text(textwrap.dedent("""
        [filters]
        include = ["ml engineer"]
        exclude = ["senior"]
        [[profile]]
        name = "robotics"
        to_env = "MAIL_TO_ROBOTICS"
        include_extra = ["robotics"]
        exclude_extra = ["operator"]
    """))
    (tmp_path / "companies.toml").write_text('[[company]]\nname="A"\nats="lever"\nslug="a"\n')
    [p] = load_config(str(tmp_path / "config.toml")).profiles
    assert (p.name, p.to_env, p.extra.include, p.extra.exclude) == ("robotics", "MAIL_TO_ROBOTICS", ["robotics"], ["senior", "operator"])
    assert p.match(j(1, "Robotics Engineer")) and p.match(j(2)) and not p.match(j(3, "Robotics Operator"))


def test_many_failing_boards_on_an_ats_that_still_works_are_not_called_an_outage(setup):
    boards, cfg = setup
    cfg.alert_after_failures = 1
    cfg.companies = [Company(n, "fake", n.lower()) for n in ("A", "B", "C", "D")]
    boards.jobs["d"] = [j(1)]
    for s in ("a", "b", "c"):
        boards.jobs[s] = FetchError(f"HTTP 404 from https://{s}.example/jobs", 404)
    r = cycle(cfg)
    assert r.problems == ["fake: 3 boards failing for 1+ runs, other boards on it still work, so check each one: "
                          "HTTP 404 (A, B, C)"]


def test_boards_behind_a_bot_check_stay_out_of_the_email(setup):
    boards, cfg = setup
    cfg.alert_after_outage = 1
    cfg.companies = [Company(n, "fake", n.lower()) for n in ("A", "B", "C")]
    for s in ("a", "b", "c"):
        boards.jobs[s] = FetchError(f"HTTP 429 from https://{s}.example/jobs: Cloudflare bot check, not a rate limit",
                                    429, blocked=True)
    r = [cycle(cfg) for _ in range(3)][-1]
    assert r.problems == [] and not r.alert_problems and all(f.blocked for f in r.fetched)
    cfg.alert_after_blocked = 2  # still reportable when asked for
    r = cycle(cfg)
    assert len(r.problems) == 1 and "Cloudflare bot check" in r.problems[0]
