from types import SimpleNamespace

import pytest

from reality.build_real_estate_ads_json import infer_portal_status
from reality.portal_fetchers import reality_aktualne_fetch


def load_reality_aktualne_fetch():
    return reality_aktualne_fetch


def test_transient_error_retries_and_records_recovery(monkeypatch):
    module = load_reality_aktualne_fetch()
    responses = iter([
        SimpleNamespace(stdout="error\n__RETRY_AFTER__:8\n__HTTP_STATUS__:502", stderr="", returncode=0),
        SimpleNamespace(stdout="ok\n__RETRY_AFTER__:0\n__HTTP_STATUS__:200", stderr="", returncode=0),
    ])
    sleeps = []
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: next(responses))
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    attempts = []
    assert module.run_fetch("https://reality.aktualne.cz/search", attempts=attempts, stage="search_fetch") == "ok"
    assert sleeps == [8]
    assert [row["http_status"] for row in attempts] == [502, 200]
    assert module.build_portal_status(attempts, [])["status"] == "no_results"
    status = infer_portal_status(
        {"portal_status": {"reality.aktualne.cz": {"status": "no_results"}}}, [], {}, attempts
    )
    assert status["reality.aktualne.cz"]["status"] == "no_results"


def test_non_transient_error_is_not_retried(monkeypatch):
    module = load_reality_aktualne_fetch()
    calls = []
    def fake_run(*args, **kwargs):
        calls.append(1)
        return SimpleNamespace(stdout="denied\n__RETRY_AFTER__:0\n__HTTP_STATUS__:403", stderr="", returncode=0)
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        module.run_fetch("https://reality.aktualne.cz/search")
    assert len(calls) == 1


def test_removed_detail_404_is_non_blocking():
    module = load_reality_aktualne_fetch()

    assert module.is_removed_detail_fetch(
        "https://reality.aktualne.cz/detail/testov/prodej-domu-testov-123.html",
        "detail_fetch",
        404,
    )
    assert module.is_removed_detail_fetch(
        "https://reality.aktualne.cz/detail/testov/prodej-domu-testov-123.html",
        "discovery_detail_fetch",
        404,
    )


def test_search_404_is_not_treated_as_removed_detail():
    module = load_reality_aktualne_fetch()

    assert not module.is_removed_detail_fetch(
        "https://reality.aktualne.cz/vyhledavani/r-3605-nachod/kralovehradecky/prodej-domy_vily.html",
        "search_fetch",
        404,
    )
    assert module.classify_fetch(404, 0, "<html>missing</html>", "") == ("blocked", "HTTP 404")


def test_municipality_search_url_uses_vypis_nabidek_endpoint():
    module = load_reality_aktualne_fetch()

    assert module.municipality_search_url("Deštné v Orlických horách") == (
        "https://reality.aktualne.cz/vypis-nabidek/"
        "?form%5Bsearch_in_city%5D=De%C5%A1tn%C3%A9+v+Orlick%C3%BDch+hor%C3%A1ch"
        "&form%5Bcena_mena%5D=1"
    )


def test_rd_title_is_normalized_to_house():
    module = load_reality_aktualne_fetch()

    assert module.infer_property_type("Prodej RD/penzionu, 3195 m2", {}) == ("house", None)


def test_parcel_area_can_be_extracted_from_description_text():
    module = load_reality_aktualne_fetch()

    assert module.extract_area_after_keywords(
        "užitná plocha 590 m2, pozemek 3 195 m2. Smíšená konstrukce.",
        ["pozemek", "pozemku", "parcela", "parcely"],
    ) == 3195


def test_homonymous_municipality_with_wrong_district_is_excluded():
    module = load_reality_aktualne_fetch()

    assert not module.municipality_matches(
        "Všestary",
        "https://reality.aktualne.cz/detail/vsestary/prodej-rodinneho-domu-280-m2-obloukova-vsestary-8616311.html",
        "Prodej rodinného domu 280 m2 Oblouková, Všestary",
        "",
        "Oblouková, Všestary, Praha-východ",
        "Hradec Králové",
    )


def test_homonymous_municipality_with_expected_district_is_retained():
    module = load_reality_aktualne_fetch()

    assert module.municipality_matches(
        "Všestary",
        "https://reality.aktualne.cz/detail/vsestary/prodej-pozemku-vsestary-123.html",
        "Prodej pozemku Všestary",
        "",
        "Rosnice, Všestary, Hradec Králové",
        "Hradec Králové",
    )


def test_expected_district_is_loaded_from_overpass_metadata():
    module = load_reality_aktualne_fetch()

    assert module.expected_district_for_municipality("Všestary") == "Hradec Králové"
