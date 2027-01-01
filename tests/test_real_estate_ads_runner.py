import json
import subprocess

import pytest

from reality.ads_codex_runner import build_prompt, cached_ads_for_prompt
from reality.ads_local_fetch import (
    REALITY_IDNES_PORTAL,
    LocalFetcherBlockedError,
    ProviderCircuitBreaker,
    cached_detail_urls_by_portal,
    cached_reality_aktualne_result_page_urls,
    cached_reality_idnes_result_page_urls,
    cached_realitymix_result_page_urls,
    combine_local_fetcher_payloads,
    merge_local_payload_into_existing_raw,
    run_local_fetchers,
)
from reality.ads_refresh_pipeline import city_refresh_summary, format_delta
from reality.ads_state import (
    daily_refresh_city_completed_today,
    select_cities,
)


@pytest.mark.parametrize("recovers", [True, False])
def test_daily_refresh_retries_failed_city_after_other_cities(monkeypatch, tmp_path, recovers):
    import sys

    from reality import run_real_estate_ads_by_city as runner

    calls = []
    final_states = []
    monkeypatch.setattr(sys, "argv", ["runner", "--daily-refresh", "--local-only", "--raw-dir", str(tmp_path)])
    monkeypatch.setattr(runner, "STOP_REQUESTED", False)
    monkeypatch.setattr(runner, "load_state", lambda path: {})
    monkeypatch.setattr(runner, "load_school_cities", lambda path: ["A", "B"])
    monkeypatch.setattr(runner, "select_cities", lambda cities, city: cities)
    monkeypatch.setattr(runner, "daily_refresh_city_completed_today", lambda state, city: False)
    monkeypatch.setattr(runner, "should_skip_city", lambda *args: False)
    monkeypatch.setattr(runner, "record_daily_refresh_city_completion", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "aggregate_outputs", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "print_city_refresh_summary", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "save_state", lambda *args: final_states.append((dict(args[6]), args[-1])))

    def fetch(city, *args, **kwargs):
        calls.append(city)
        if city == "A" and (calls.count("A") == 1 or not recovers):
            raise RuntimeError("HTTP 502")
        return True

    monkeypatch.setattr(runner, "run_local_fetchers", fetch)
    runner.main()
    assert calls == ["A", "B", "A"]
    failures, status = final_states[-1]
    assert status == ("completed" if recovers else "completed-with-failures")
    assert set(failures) == (set() if recovers else {"A"})


def test_daily_refresh_guard_is_per_municipality():
    state = {
        "daily_refresh": {
            "cities": {
                "Opočno": {
                    "last_completed_on": "2026-06-05",
                    "last_completed_at": "2026-06-05T09:00:00+0200",
                }
            }
        }
    }

    assert daily_refresh_city_completed_today(state, "Opočno", today="2026-06-05")
    assert not daily_refresh_city_completed_today(state, "Nové Město nad Metují", today="2026-06-05")


def test_idnes_circuit_breaker_disables_after_consecutive_failures():
    breaker = ProviderCircuitBreaker(threshold=3)
    portals = {"reality.idnes.cz", "realitymix.cz", "sreality.cz"}

    first = LocalFetcherBlockedError(REALITY_IDNES_PORTAL, ["curl exited with 56"])
    second = LocalFetcherBlockedError(REALITY_IDNES_PORTAL, ["HTTP 500"])
    third = LocalFetcherBlockedError(REALITY_IDNES_PORTAL, ["curl exited with 56"])

    assert not breaker.record_failure(first)
    assert breaker.effective_local_portals(portals) == portals
    assert not breaker.record_failure(second)
    assert breaker.effective_local_portals(portals) == portals
    assert breaker.record_failure(third)
    assert breaker.effective_local_portals(portals) == {"realitymix.cz", "sreality.cz"}


def test_idnes_circuit_breaker_resets_after_success():
    breaker = ProviderCircuitBreaker(threshold=2)
    error = LocalFetcherBlockedError(REALITY_IDNES_PORTAL, ["HTTP 500"])

    assert not breaker.record_failure(error)
    breaker.record_success(REALITY_IDNES_PORTAL)
    assert not breaker.record_failure(error)
    assert REALITY_IDNES_PORTAL in breaker.effective_local_portals({REALITY_IDNES_PORTAL})


def test_circuit_breaker_ignores_other_portals():
    breaker = ProviderCircuitBreaker(threshold=1)
    error = LocalFetcherBlockedError("realitymix.cz", ["root fetch failed"])

    assert not breaker.record_failure(error)
    assert breaker.effective_local_portals({"realitymix.cz"}) == {"realitymix.cz"}


def test_daily_refresh_guard_expires_next_day():
    state = {
        "daily_refresh": {
            "cities": {
                "Opočno": {
                    "last_completed_on": "2026-06-05",
                    "last_completed_at": "2026-06-05T09:00:00+0200",
                }
            }
        }
    }

    assert not daily_refresh_city_completed_today(state, "Opočno", today="2026-06-06")


def test_select_cities_returns_exact_city():
    cities = ["Opočno", "Deštné v Orlických horách"]

    assert select_cities(cities, "Deštné v Orlických horách") == ["Deštné v Orlických horách"]


def test_select_cities_accepts_slug_equivalent_city():
    cities = ["Opočno", "Deštné v Orlických horách"]

    assert select_cities(cities, "Destne v Orlickych horach") == ["Deštné v Orlických horách"]


def test_select_cities_raises_for_unknown_city():
    try:
        select_cities(["Opočno"], "Unknown")
    except ValueError as exc:
        assert "unknown city" in str(exc)
    else:
        raise AssertionError("expected unknown city to fail")


def test_city_refresh_summary_reports_deltas_new_ads_and_price_changes():
    previous_aggregate = {
        "cities": {
            "Opočno": {
                "ads": [
                    {
                        "title": "Existing house",
                        "location": "Opočno",
                        "property_type": "house",
                        "price_czk": 5000000,
                        "house_area_m2": 120,
                        "land_area_m2": 1200,
                        "urls": ["https://example.test/existing"],
                    },
                    {
                        "title": "Removed house",
                        "location": "Opočno",
                        "property_type": "house",
                        "price_czk": 4000000,
                        "house_area_m2": 90,
                        "land_area_m2": 1100,
                        "urls": ["https://example.test/removed"],
                    },
                ],
                "hidden_ads": [],
            }
        }
    }
    current_aggregate = {
        "cities": {
            "Opočno": {
                "ads": [
                    {
                        "title": "Existing house",
                        "location": "Opočno",
                        "property_type": "house",
                        "price_czk": 4750000,
                        "house_area_m2": 120,
                        "land_area_m2": 1200,
                        "urls": ["https://example.test/existing"],
                    },
                    {
                        "title": "New house",
                        "location": "Opočno",
                        "property_type": "house",
                        "price_czk": 6000000,
                        "house_area_m2": 130,
                        "land_area_m2": 1300,
                        "urls": ["https://example.test/new"],
                    },
                ],
                "hidden_ads": [
                    {
                        "title": "Removed house",
                        "location": "Opočno",
                        "property_type": "house",
                        "price_czk": 4000000,
                        "house_area_m2": 90,
                        "land_area_m2": 1100,
                        "urls": ["https://example.test/removed"],
                    }
                ],
            }
        }
    }

    assert city_refresh_summary(current_aggregate, previous_aggregate, "Opočno") == {
        "active": 2,
        "active_delta": 0,
        "hidden": 1,
        "hidden_delta": 1,
        "new": 1,
        "price_changed": 1,
    }


def test_format_delta_shows_explicit_plus_for_positive_values():
    assert format_delta(2) == "+2"
    assert format_delta(0) == "0"
    assert format_delta(-1) == "-1"


def test_cached_detail_urls_are_grouped_by_supported_local_fetcher_portal():
    previous_aggregate = {
        "cities": {
            "Opočno": {
                "ads": [
                    {
                        "urls": [
                            "https://realitymix.cz/detail/opocno/example-456.html",
                            "https://reality.aktualne.cz/detail/opocno/example-789.html",
                            "https://reality.idnes.cz/detail/prodej/dum/opocno/abc/",
                        ]
                    }
                ]
            }
        }
    }

    urls = cached_detail_urls_by_portal(previous_aggregate, "Opočno")

    assert urls["realitymix.cz"] == ["https://realitymix.cz/detail/opocno/example-456.html"]
    assert urls["reality.aktualne.cz"] == ["https://reality.aktualne.cz/detail/opocno/example-789.html"]
    assert urls["reality.idnes.cz"] == ["https://reality.idnes.cz/detail/prodej/dum/opocno/abc/"]


def test_cached_detail_urls_include_hidden_historical_ads():
    previous_aggregate = {
        "cities": {
            "Třebechovice pod Orebem": {
                "ads": [
                    {
                        "urls": [
                            "https://reality.aktualne.cz/detail/trebechovice-pod-orebem/current.html",
                            "https://realitymix.cz/detail/trebechovice-pod-orebem/old-mix.html",
                        ]
                    }
                ],
                "hidden_ads": [
                    {
                        "urls": [
                            "https://realitymix.cz/detail/trebechovice-pod-orebem/old-mix.html",
                            "https://reality.idnes.cz/detail/prodej/dum/trebechovice-pod-orebem/old-idnes/",
                        ]
                    }
                ],
            }
        }
    }

    urls = cached_detail_urls_by_portal(previous_aggregate, "Třebechovice pod Orebem")

    assert urls["reality.aktualne.cz"] == ["https://reality.aktualne.cz/detail/trebechovice-pod-orebem/current.html"]
    assert urls["realitymix.cz"] == ["https://realitymix.cz/detail/trebechovice-pod-orebem/old-mix.html"]
    assert urls["reality.idnes.cz"] == ["https://reality.idnes.cz/detail/prodej/dum/trebechovice-pod-orebem/old-idnes/"]


def test_cached_ads_for_prompt_include_hidden_historical_ads():
    previous_aggregate = {
        "cities": {
            "Třebechovice pod Orebem": {
                "ads": [
                    {
                        "title": "Current house",
                        "location": "Nepasice",
                        "property_type": "house",
                        "price": "9 500 000 Kč",
                        "house_area_m2": "150",
                        "land_area_m2": "2700",
                        "urls": ["https://reality.aktualne.cz/detail/current.html"],
                    }
                ],
                "hidden_ads": [
                    {
                        "title": "Old iDNES house",
                        "location": "Třebechovice pod Orebem",
                        "property_type": "house",
                        "price": "8 900 000 Kč",
                        "house_area_m2": "180",
                        "land_area_m2": "1250",
                        "urls": ["https://reality.idnes.cz/detail/prodej/dum/trebechovice-pod-orebem/old-idnes/"],
                    }
                ],
            }
        }
    }

    cached_ads = cached_ads_for_prompt(previous_aggregate, "Třebechovice pod Orebem")

    assert [ad["status"] for ad in cached_ads] == ["active", "hidden"]
    assert cached_ads[1]["title"] == "Old iDNES house"
    assert cached_ads[1]["urls"] == ["https://reality.idnes.cz/detail/prodej/dum/trebechovice-pod-orebem/old-idnes/"]


def test_cached_ads_for_prompt_handles_hidden_only_city():
    previous_aggregate = {
        "cities": {
            "Třebechovice pod Orebem": {
                "hidden_ads": [
                    {
                        "title": "Old RealityMix listing",
                        "urls": ["https://realitymix.cz/detail/trebechovice-pod-orebem/old-mix.html"],
                    }
                ],
            }
        }
    }

    cached_ads = cached_ads_for_prompt(previous_aggregate, "Třebechovice pod Orebem")

    assert cached_ads == [
        {
            "status": "hidden",
            "title": "Old RealityMix listing",
            "location": None,
            "property_type": None,
            "price": None,
            "house_area_m2": None,
            "land_area_m2": None,
            "urls": ["https://realitymix.cz/detail/trebechovice-pod-orebem/old-mix.html"],
        }
    ]


def test_build_prompt_labels_cached_hidden_ads_as_historical():
    prompt = build_prompt("Třebechovice pod Orebem", cached_ads=[{"status": "hidden", "title": "Old listing"}])

    assert "Known ads from the previous local aggregate" in prompt
    assert "status: hidden" in prompt
    assert "Previous ads:" in prompt
    assert "Previous active ads:" not in prompt


def test_cached_realitymix_result_page_urls_are_grouped_by_category():
    previous_aggregate = {
        "cities": {
            "Opočno": {
                "fetch_attempts": [
                    {
                        "portal": "realitymix.cz",
                        "url": "https://realitymix.cz/reality/domy/prodej/kralovehradecky/rychnov-nad-kneznou/opocno",
                        "stage": "house_result_fetch",
                        "status": "ok",
                    },
                    {
                        "portal": "realitymix.cz",
                        "url": "https://realitymix.cz/reality/pozemky/pro-bydleni/kralovehradecky/rychnov-nad-kneznou/opocno",
                        "stage": "land_result_fetch",
                        "status": "ok",
                    },
                    {
                        "portal": "realitymix.cz",
                        "url": "https://realitymix.cz/reality/pozemky/pro-bydleni/kralovehradecky/rychnov-nad-kneznou/opocno",
                        "stage": "land_result_fetch",
                        "status": "fetch_error",
                    },
                ]
            }
        }
    }

    urls = cached_realitymix_result_page_urls(previous_aggregate, "Opočno")

    assert urls == {
        "house": "https://realitymix.cz/reality/domy/prodej/kralovehradecky/rychnov-nad-kneznou/opocno",
        "land": "https://realitymix.cz/reality/pozemky/pro-bydleni/kralovehradecky/rychnov-nad-kneznou/opocno",
    }


def test_cached_reality_aktualne_result_page_urls_ignore_detail_pages():
    previous_aggregate = {
        "cities": {
            "České Meziříčí": {
                "fetch_attempts": [
                    {
                        "portal": "reality.aktualne.cz",
                        "url": "https://reality.aktualne.cz/vyhledavani/r-3607-rychnov-nad-kneznou/kralovehradecky/prodej-domy_vily.html",
                        "stage": "search_fetch",
                        "status": "ok",
                    },
                    {
                        "portal": "reality.aktualne.cz",
                        "url": "https://reality.aktualne.cz/detail/ceske-mezirici/example.html",
                        "stage": "detail_fetch",
                        "status": "ok",
                    },
                    {
                        "portal": "reality.aktualne.cz",
                        "url": "https://reality.aktualne.cz/vyhledavani/r-3607-rychnov-nad-kneznou/kralovehradecky/prodej-pozemky.html",
                        "stage": "search_fetch",
                        "status": "fetch_error",
                    },
                ]
            }
        }
    }

    urls = cached_reality_aktualne_result_page_urls(previous_aggregate, "České Meziříčí")

    assert urls == [
        "https://reality.aktualne.cz/vyhledavani/r-3607-rychnov-nad-kneznou/kralovehradecky/prodej-domy_vily.html",
    ]


def test_cached_reality_idnes_result_page_urls_ignore_detail_pages():
    previous_aggregate = {
        "cities": {
            "Librantice": {
                "fetch_attempts": [
                    {
                        "portal": "reality.idnes.cz",
                        "url": "https://reality.idnes.cz/s/prodej/domy/?s-l=CAST_OBCE-83488",
                        "stage": "search_fetch",
                        "status": "ok",
                    },
                    {
                        "portal": "reality.idnes.cz",
                        "url": "https://reality.idnes.cz/detail/prodej/dum/librantice/example/",
                        "stage": "detail_fetch",
                        "status": "ok",
                    },
                    {
                        "portal": "reality.idnes.cz",
                        "url": "https://reality.idnes.cz/s/prodej/pozemky/?s-l=CAST_OBCE-83488",
                        "stage": "search_fetch",
                        "status": "fetch_error",
                    },
                ]
            }
        }
    }

    urls = cached_reality_idnes_result_page_urls(previous_aggregate, "Librantice")

    assert urls == ["https://reality.idnes.cz/s/prodej/domy/?s-l=CAST_OBCE-83488"]


def test_local_fetcher_payloads_are_combined_into_raw_city_payload():
    payload = combine_local_fetcher_payloads(
        "Opočno",
        [
            {
                "assumptions": ["worker assumption"],
                "coverage": {
                    "workers_with_results": 1,
                    "candidates_gathered": 2,
                    "rows_retained": 1,
                    "zero_result_portals": [],
                    "blocked_portals": [],
                },
                "portal_status": {"realitymix.cz": {"status": "ok"}},
                "fetch_attempts": [{"portal": "realitymix.cz", "url": "https://example.test", "stage": "detail_fetch", "attempt": 1, "status": "ok"}],
                "gaps": ["gap"],
                "listings": [{"title": "Listing"}],
            }
        ],
    )

    assert payload["city"] == "Opočno"
    assert payload["coverage"]["workers_launched"] == 1
    assert payload["coverage"]["candidates_gathered"] == 2
    assert payload["coverage"]["rows_retained"] == 1
    assert payload["portal_status"]["realitymix.cz"]["status"] == "ok"
    assert payload["listings"] == [{"title": "Listing"}]


def test_local_fetcher_can_be_limited_to_one_portal(tmp_path, monkeypatch):
    commands = []

    def fake_run(cmd, check, capture_output, text):
        commands.append(cmd)
        portal = "realitymix.cz" if cmd[2] == "reality.portal_fetchers.realitymix_fetch" else "unexpected.test"
        payload = {
            "city": "Portal Filter",
            "query": {
                "municipality": "Portal Filter",
                "location_scope": "municipality_only",
                "country": "Czech Republic",
                "property_types": ["house", "chalupa", "land"],
                "land_size_min_m2": 1000,
            },
            "assumptions": [],
            "coverage": {
                "workers_launched": 1,
                "workers_with_results": 0,
                "candidates_gathered": 0,
                "rows_retained": 0,
                "zero_result_portals": [portal],
                "blocked_portals": [],
            },
            "portal_status": {portal: {"status": "no_results"}},
            "fetch_attempts": [],
            "gaps": [],
            "listings": [],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("reality.ads_local_fetch.subprocess.run", fake_run)

    assert run_local_fetchers(
        "Portal Filter",
        tmp_path,
        tmp_path / "raw.json",
        previous_aggregate=None,
        local_portals={"realitymix.cz"},
    )

    assert [cmd[1:3] for cmd in commands] == [["-m", "reality.portal_fetchers.realitymix_fetch"]]


def test_merge_local_payload_replaces_only_refreshed_portal_rows():
    existing = {
        "city": "Dobruška",
        "query": {"municipality": "Dobruška"},
        "coverage": {
            "workers_launched": 2,
            "workers_with_results": 2,
            "candidates_gathered": 2,
            "rows_retained": 2,
            "zero_result_portals": [],
            "blocked_portals": [],
        },
        "portal_status": {
            "reality.idnes.cz": {"status": "ok"},
            "realitymix.cz": {"status": "ok"},
        },
        "fetch_attempts": [
            {"portal": "reality.idnes.cz", "url": "https://reality.idnes.cz/detail/1", "stage": "detail_fetch", "attempt": 1, "status": "ok"},
            {"portal": "realitymix.cz", "url": "https://realitymix.cz/detail/dobruska/old.html", "stage": "detail_fetch", "attempt": 1, "status": "ok"},
        ],
        "gaps": ["old-gap", "idnes-discovery-used-municipality-slug-fallback"],
        "assumptions": ["old-assumption"],
        "listings": [
            {
                "portal": ["reality.idnes.cz"],
                "title": "iDNES house",
                "location": "Dobruška",
                "property_type": "house",
                "urls": ["https://reality.idnes.cz/detail/1"],
            },
            {
                "portal": ["realitymix.cz"],
                "title": "Old RealityMix house",
                "location": "Dobruška",
                "property_type": "house",
                "urls": ["https://realitymix.cz/detail/dobruska/old.html"],
            },
        ],
    }
    local = {
        "city": "Dobruška",
        "query": {"municipality": "Dobruška"},
        "coverage": {
            "workers_launched": 1,
            "workers_with_results": 1,
            "candidates_gathered": 1,
            "rows_retained": 1,
            "zero_result_portals": [],
            "blocked_portals": [],
        },
        "portal_status": {"realitymix.cz": {"status": "ok"}},
        "fetch_attempts": [
            {"portal": "realitymix.cz", "url": "https://realitymix.cz/detail/dobruska/new.html", "stage": "detail_fetch", "attempt": 1, "status": "ok"},
        ],
        "gaps": ["new-realitymix-gap"],
        "assumptions": ["new-realitymix-assumption"],
        "listings": [
            {
                "portal": ["realitymix.cz"],
                "title": "New RealityMix house",
                "location": "Dobruška",
                "property_type": "house",
                "urls": ["https://realitymix.cz/detail/dobruska/new.html"],
            }
        ],
    }

    merged = merge_local_payload_into_existing_raw(existing, local)

    assert [row["title"] for row in merged["listings"]] == ["iDNES house", "New RealityMix house"]
    assert set(merged["portal_status"]) == {"reality.idnes.cz", "realitymix.cz"}
    assert [attempt["portal"] for attempt in merged["fetch_attempts"]] == ["reality.idnes.cz", "realitymix.cz"]
    assert merged["coverage"]["workers_launched"] == 2
    assert merged["coverage"]["workers_with_results"] == 2
    assert merged["gaps"] == ["old-gap", "idnes-discovery-used-municipality-slug-fallback", "new-realitymix-gap"]


def test_merge_local_payload_removes_gaps_for_refreshed_portal():
    existing = {
        "city": "Opočno",
        "portal_status": {"reality.idnes.cz": {"status": "fallback_page"}},
        "fetch_attempts": [],
        "gaps": ["idnes-discovery-used-municipality-slug-fallback", "unrelated-gap"],
        "listings": [],
    }
    local = {
        "city": "Opočno",
        "portal_status": {"reality.idnes.cz": {"status": "no_results"}},
        "fetch_attempts": [],
        "gaps": ["idnes-discovery-used-locality-id-cache"],
        "listings": [],
    }

    merged = merge_local_payload_into_existing_raw(existing, local)

    assert merged["gaps"] == ["unrelated-gap", "idnes-discovery-used-locality-id-cache"]


def test_cached_idnes_result_pages_exclude_unscoped_category_pages():
    aggregate = {
        "cities": {
            "Opočno": {
                "fetch_attempts": [
                    {"portal": "reality.idnes.cz", "url": "https://reality.idnes.cz/s/prodej/domy/", "stage": "search_fetch", "status": "ok"},
                    {"portal": "reality.idnes.cz", "url": "https://reality.idnes.cz/s/prodej/pozemky/?s-l=CAST_OBCE-111953", "stage": "search_fetch", "status": "ok"},
                ]
            }
        }
    }

    assert cached_reality_idnes_result_page_urls(aggregate, "Opočno") == [
        "https://reality.idnes.cz/s/prodej/pozemky/?s-l=CAST_OBCE-111953"
    ]


def test_local_fetchers_run_realitymix_discovery_without_cached_urls(tmp_path, monkeypatch):
    commands = []

    def fake_run(cmd, check, capture_output, text):
        commands.append(cmd)
        payload = {
            "city": "Zero Cache",
            "query": {
                "municipality": "Zero Cache",
                "location_scope": "municipality_only",
                "country": "Czech Republic",
                "property_types": ["house", "chalupa", "land"],
                "land_size_min_m2": 1000,
            },
            "assumptions": [],
            "coverage": {
                "workers_launched": 1,
                "workers_with_results": 0,
                "candidates_gathered": 0,
                "rows_retained": 0,
                "zero_result_portals": ["realitymix.cz"],
                "blocked_portals": [],
            },
            "portal_status": {"realitymix.cz": {"status": "no_results"}},
            "fetch_attempts": [],
            "gaps": [],
            "listings": [],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("reality.ads_local_fetch.subprocess.run", fake_run)

    output_path = tmp_path / "raw.json"
    assert run_local_fetchers("Zero Cache", tmp_path, output_path, previous_aggregate=None)

    realitymix_commands = [cmd for cmd in commands if cmd[2] == "reality.portal_fetchers.realitymix_fetch"]
    assert len(realitymix_commands) == 1
    assert "--discover-results" in realitymix_commands[0]
    assert "--detail-url" not in realitymix_commands[0]
    assert output_path.exists()


def test_local_fetchers_pass_cached_realitymix_result_page_urls(tmp_path, monkeypatch):
    commands = []

    def fake_run(cmd, check, capture_output, text):
        commands.append(cmd)
        payload = {
            "city": "Opočno",
            "query": {
                "municipality": "Opočno",
                "location_scope": "municipality_only",
                "country": "Czech Republic",
                "property_types": ["house", "chalupa", "land"],
                "land_size_min_m2": 1000,
            },
            "assumptions": [],
            "coverage": {
                "workers_launched": 1,
                "workers_with_results": 0,
                "candidates_gathered": 0,
                "rows_retained": 0,
                "zero_result_portals": ["realitymix.cz"],
                "blocked_portals": [],
            },
            "portal_status": {"realitymix.cz": {"status": "no_results"}},
            "fetch_attempts": [],
            "gaps": [],
            "listings": [],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    previous_aggregate = {
        "cities": {
            "Opočno": {
                "fetch_attempts": [
                    {
                        "portal": "realitymix.cz",
                        "url": "https://realitymix.cz/reality/domy/prodej/kralovehradecky/rychnov-nad-kneznou/opocno",
                        "stage": "house_result_fetch",
                        "status": "ok",
                    },
                    {
                        "portal": "realitymix.cz",
                        "url": "https://realitymix.cz/reality/pozemky/pro-bydleni/kralovehradecky/rychnov-nad-kneznou/opocno",
                        "stage": "land_result_fetch",
                        "status": "ok",
                    },
                ],
            }
        }
    }
    monkeypatch.setattr("reality.ads_local_fetch.subprocess.run", fake_run)

    assert run_local_fetchers("Opočno", tmp_path, tmp_path / "raw.json", previous_aggregate)

    realitymix_commands = [cmd for cmd in commands if cmd[2] == "reality.portal_fetchers.realitymix_fetch"]
    assert len(realitymix_commands) == 1
    assert "--house-page-url" in realitymix_commands[0]
    assert "--land-page-url" in realitymix_commands[0]
    assert "https://realitymix.cz/reality/domy/prodej/kralovehradecky/rychnov-nad-kneznou/opocno" in realitymix_commands[0]
    assert "https://realitymix.cz/reality/pozemky/pro-bydleni/kralovehradecky/rychnov-nad-kneznou/opocno" in realitymix_commands[0]


def test_local_fetchers_pass_cached_reality_idnes_detail_urls(tmp_path, monkeypatch):
    commands = []

    def fake_run(cmd, check, capture_output, text):
        commands.append(cmd)
        payload = {
            "city": "Librantice",
            "query": {
                "municipality": "Librantice",
                "location_scope": "municipality_only",
                "country": "Czech Republic",
                "property_types": ["house", "chalupa", "land"],
                "land_size_min_m2": 1000,
            },
            "assumptions": [],
            "coverage": {
                "workers_launched": 1,
                "workers_with_results": 1,
                "candidates_gathered": 1,
                "rows_retained": 1,
                "zero_result_portals": [],
                "blocked_portals": [],
            },
            "portal_status": {"reality.idnes.cz": {"status": "ok"}},
            "fetch_attempts": [],
            "gaps": [],
            "listings": [{"portal": ["reality.idnes.cz"], "title": "iDNES land"}],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    previous_aggregate = {
        "cities": {
            "Librantice": {
                "ads": [
                    {
                        "portal": ["reality.idnes.cz"],
                        "urls": ["https://reality.idnes.cz/detail/prodej/pozemek/librantice/6915d21cf78ea8ee7a08c865/"],
                    }
                ]
            }
        }
    }
    monkeypatch.setattr("reality.ads_local_fetch.subprocess.run", fake_run)

    assert run_local_fetchers("Librantice", tmp_path, tmp_path / "raw.json", previous_aggregate)

    assert commands[0][1:3] == ["-m", "reality.portal_fetchers.reality_idnes_fetch"]
    assert "--discover-results" in commands[0]
    assert "--detail-url" in commands[0]
    assert "https://reality.idnes.cz/detail/prodej/pozemek/librantice/6915d21cf78ea8ee7a08c865/" in commands[0]


def test_local_fetchers_pass_cached_reality_idnes_result_page_urls_without_cached_details(tmp_path, monkeypatch):
    commands = []

    def fake_run(cmd, check, capture_output, text):
        commands.append(cmd)
        payload = {
            "city": "Librantice",
            "query": {
                "municipality": "Librantice",
                "location_scope": "municipality_only",
                "country": "Czech Republic",
                "property_types": ["house", "chalupa", "land"],
                "land_size_min_m2": 1000,
            },
            "assumptions": [],
            "coverage": {
                "workers_launched": 1,
                "workers_with_results": 0,
                "candidates_gathered": 0,
                "rows_retained": 0,
                "zero_result_portals": ["reality.idnes.cz"],
                "blocked_portals": [],
            },
            "portal_status": {"reality.idnes.cz": {"status": "no_results"}},
            "fetch_attempts": [],
            "gaps": [],
            "listings": [],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    previous_aggregate = {
        "cities": {
            "Librantice": {
                "fetch_attempts": [
                    {
                        "portal": "reality.idnes.cz",
                        "url": "https://reality.idnes.cz/s/prodej/domy/?s-l=CAST_OBCE-83488",
                        "stage": "search_fetch",
                        "status": "ok",
                    }
                ]
            }
        }
    }
    monkeypatch.setattr("reality.ads_local_fetch.subprocess.run", fake_run)

    assert run_local_fetchers("Librantice", tmp_path, tmp_path / "raw.json", previous_aggregate)

    assert commands[0][1:3] == ["-m", "reality.portal_fetchers.reality_idnes_fetch"]
    assert "--result-url" in commands[0]
    assert "--discover-results" in commands[0]
    assert "https://reality.idnes.cz/s/prodej/domy/?s-l=CAST_OBCE-83488" in commands[0]
    assert "--detail-url" not in commands[0]


def test_local_fetchers_pass_cached_reality_aktualne_result_page_urls_and_discovery(tmp_path, monkeypatch):
    commands = []

    def fake_run(cmd, check, capture_output, text):
        commands.append(cmd)
        payload = {
            "city": "České Meziříčí",
            "query": {
                "municipality": "České Meziříčí",
                "location_scope": "municipality_only",
                "country": "Czech Republic",
                "property_types": ["house", "chalupa", "land"],
                "land_size_min_m2": 1000,
            },
            "assumptions": [],
            "coverage": {
                "workers_launched": 1,
                "workers_with_results": 0,
                "candidates_gathered": 0,
                "rows_retained": 0,
                "zero_result_portals": ["reality.aktualne.cz"],
                "blocked_portals": [],
            },
            "portal_status": {"reality.aktualne.cz": {"status": "no_results"}},
            "fetch_attempts": [],
            "gaps": [],
            "listings": [],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    previous_aggregate = {
        "cities": {
            "České Meziříčí": {
                "fetch_attempts": [
                    {
                        "portal": "reality.aktualne.cz",
                        "url": "https://reality.aktualne.cz/vyhledavani/r-3607-rychnov-nad-kneznou/kralovehradecky/prodej-domy_vily.html",
                        "stage": "search_fetch",
                        "status": "ok",
                    }
                ],
            }
        }
    }
    monkeypatch.setattr("reality.ads_local_fetch.subprocess.run", fake_run)

    assert run_local_fetchers("České Meziříčí", tmp_path, tmp_path / "raw.json", previous_aggregate)

    matching_commands = [cmd for cmd in commands if cmd[2] == "reality.portal_fetchers.reality_aktualne_fetch"]
    assert len(matching_commands) == 1
    assert "--discover-results" in matching_commands[0]
    assert "--result-url" in matching_commands[0]
    assert "https://reality.aktualne.cz/vyhledavani/r-3607-rychnov-nad-kneznou/kralovehradecky/prodej-domy_vily.html" in matching_commands[0]


def test_local_fetchers_run_sreality_discovery_without_cache(tmp_path, monkeypatch):
    commands = []

    def fake_run(cmd, check, capture_output, text):
        commands.append(cmd)
        payload = {
            "city": "Česká Třebová",
            "query": {
                "municipality": "Česká Třebová",
                "location_scope": "municipality_only",
                "country": "Czech Republic",
                "property_types": ["house", "chalupa", "land"],
                "land_size_min_m2": 1000,
            },
            "assumptions": [],
            "coverage": {
                "workers_launched": 1,
                "workers_with_results": 0,
                "candidates_gathered": 0,
                "rows_retained": 0,
                "zero_result_portals": ["sreality.cz"],
                "blocked_portals": [],
            },
            "portal_status": {"sreality.cz": {"status": "no_results"}},
            "fetch_attempts": [],
            "gaps": [],
            "listings": [],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("reality.ads_local_fetch.subprocess.run", fake_run)

    assert run_local_fetchers(
        "Česká Třebová",
        tmp_path,
        tmp_path / "raw.json",
        previous_aggregate=None,
        local_portals={"sreality.cz"},
    )

    assert len(commands) == 1
    assert commands[0][1:3] == ["-m", "reality.portal_fetchers.sreality_fetch"]
    assert "--discover-results" in commands[0]
    assert "--detail-url" not in commands[0]


def test_local_fetchers_raise_when_helper_reports_blocked_requests(tmp_path, monkeypatch):
    def fake_run(cmd, check, capture_output, text):
        payload = {
            "city": "Blocked",
            "query": {
                "municipality": "Blocked",
                "location_scope": "municipality_only",
                "country": "Czech Republic",
                "property_types": ["house", "chalupa", "land"],
                "land_size_min_m2": 1000,
            },
            "assumptions": [],
            "coverage": {
                "workers_launched": 1,
                "workers_with_results": 0,
                "candidates_gathered": 0,
                "rows_retained": 0,
                "zero_result_portals": ["realitymix.cz"],
                "blocked_portals": ["realitymix.cz root fetch failed"],
            },
            "portal_status": {"realitymix.cz": {"status": "fetch_error"}},
            "fetch_attempts": [],
            "gaps": ["category-fetch-error:land"],
            "listings": [],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("reality.ads_local_fetch.subprocess.run", fake_run)

    output_path = tmp_path / "raw.json"
    try:
        run_local_fetchers("Blocked", tmp_path, output_path, previous_aggregate=None)
    except RuntimeError as exc:
        assert "blocked or failed requests" in str(exc)
    else:
        raise AssertionError("expected helper-reported blocked requests to fail local fetch")

    assert not output_path.exists()
