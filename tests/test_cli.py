import datetime as dt
from zoneinfo import ZoneInfo

from pbkb.cli import night_window

TZ = ZoneInfo("Europe/Paris")


def at(day, hm):
    return dt.datetime.combine(dt.date(2026, 11, day), dt.time.fromisoformat(hm), TZ)


def test_night_window():
    assert night_window(at(29, "15:00"), "00:30", "06:00") == (at(30, "00:30"), at(30, "06:00"))
    assert night_window(at(29, "01:00"), "00:30", "06:00") == (at(29, "00:30"), at(29, "06:00"))
    # créneau à cheval sur minuit
    assert night_window(at(29, "23:30"), "23:00", "05:00") == (at(29, "23:00"), at(30, "05:00"))
    assert night_window(at(30, "02:00"), "23:00", "05:00") == (at(29, "23:00"), at(30, "05:00"))


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_night_slot_retries_until_success():
    from pbkb.cli import run_night_slot

    clock, calls = Clock(), []

    def ingest(deadline):
        calls.append(clock.t)
        if len(calls) < 3:
            raise ConnectionError("IA-Station injoignable")

    assert run_night_slot(ingest, deadline=3600, retry_s=600, now=clock.now, sleep=clock.sleep)
    assert calls == [0, 600, 1200]


def test_night_slot_gives_up_before_deadline():
    from pbkb.cli import run_night_slot

    clock, calls = Clock(), []

    def ingest(deadline):
        calls.append(clock.t)
        raise ConnectionError("IA-Station injoignable")

    assert not run_night_slot(ingest, deadline=1700, retry_s=600, now=clock.now, sleep=clock.sleep)
    assert calls == [0, 600, 1200]  # à 1200 il ne reste que 500 s : abandon


def test_night_slot_success_first_try():
    from pbkb.cli import run_night_slot

    clock = Clock()
    assert run_night_slot(lambda d: None, deadline=100, retry_s=600, now=clock.now, sleep=clock.sleep)
    assert clock.t == 0


def test_night_slot_gives_up_when_deadline_already_passed(caplog):
    """Un échec qui survient après la fin du créneau ne déclenche aucun nouvel essai."""
    from pbkb.cli import run_night_slot

    clock, calls = Clock(), []
    clock.t = 5000

    def ingest(deadline):
        calls.append(deadline)
        raise ConnectionError("IA-Station injoignable")

    with caplog.at_level("INFO"):
        assert not run_night_slot(ingest, deadline=3600, retry_s=600, now=clock.now, sleep=clock.sleep)
    assert calls == [3600] and clock.t == 5000
    assert "abandon jusqu'à la nuit prochaine" in caplog.text


def test_night_slot_keeps_the_same_deadline_and_logs(caplog):
    from pbkb.cli import run_night_slot

    clock, deadlines = Clock(), []

    def ingest(deadline):
        deadlines.append(deadline)
        if len(deadlines) == 1:
            raise ConnectionError("IA-Station injoignable")

    with caplog.at_level("INFO"):
        assert run_night_slot(ingest, deadline=3600, retry_s=600, now=clock.now, sleep=clock.sleep)
    assert deadlines == [3600, 3600]  # le créneau ne s'allonge pas d'un essai à l'autre
    assert "Nouvel essai dans 10 min" in caplog.text
    assert "réussie à la tentative 2" in caplog.text


def test_night_slot_does_not_swallow_interrupts():
    """Un arrêt du conteneur (Ctrl-C, SIGINT) n'est pas pris pour un échec à réessayer."""
    import pytest

    from pbkb.cli import run_night_slot

    clock = Clock()

    def ingest(deadline):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_night_slot(ingest, deadline=3600, retry_s=600, now=clock.now, sleep=clock.sleep)
    assert clock.t == 0


class FlakyEmbedder:
    """IA-Station qui tombe après `ok` appels, puis revient quand `down` repasse à False."""

    def __init__(self, ok):
        from conftest import FakeEmbedder

        self.inner, self.ok, self.calls, self.down = FakeEmbedder(), ok, 0, True

    def embed(self, texts):
        import httpx

        self.calls += 1
        if self.calls > self.ok and self.down:
            raise httpx.ConnectTimeout("timed out")
        return self.inner.embed(texts)


def _kb():
    from conftest import FakeNextcloud, make_pdf

    return FakeNextcloud({f"/KB/doc{i}.pdf": ("e", make_pdf([f"Salon numéro {i} hauteur 4 m"])) for i in range(4)})


def _proc():
    from pbkb.ingest import Processors

    return Processors(chunk_size=400, overlap=50, min_native_chars=20, dpi=72)


def test_ingest_stops_when_ia_station_goes_down(tmp_path, store, acl):
    """IA-Station tombe en cours de route : on s'arrête au premier fichier au lieu d'attendre le
    délai de connexion sur chacun des suivants, et l'avancement est conservé."""
    import json

    import pytest

    from pbkb.index_status import StatusWriter
    from pbkb.ingest import ServiceUnreachable, State, run_ingest

    emb, state = FlakyEmbedder(ok=1), State(tmp_path / "st.json")
    status = StatusWriter(tmp_path / "status.json")
    with pytest.raises(ServiceUnreachable):
        run_ingest(_kb(), store, emb, acl, state, ["/KB"], _proc(), status=status)
    assert emb.calls == 2  # doc0 indexé, doc1 en échec, doc2 et doc3 pas tentés
    assert [f["path"] for f in State(tmp_path / "st.json").files.values()] == ["/KB/doc0.pdf"]
    st = json.loads((tmp_path / "status.json").read_text())
    assert st["running"] is False and st["indexed"] == 1 and st["errors"] == 1


def test_night_slot_resumes_after_ia_station_comes_back(tmp_path, store, acl):
    """Bout à bout : échec à la 1re tentative, IA-Station revient, la 2e reprend là où on s'était arrêté."""
    from pbkb.cli import run_night_slot
    from pbkb.ingest import State, run_ingest

    clock, emb, nc, reports = Clock(), FlakyEmbedder(ok=1), _kb(), []

    def ingest(deadline):
        reports.append(run_ingest(nc, store, emb, acl, State(tmp_path / "st.json"), ["/KB"], _proc()))

    def sleep(s):
        clock.sleep(s)
        emb.down = False  # IA-Station redémarrée pendant l'attente

    assert run_night_slot(ingest, deadline=3600, retry_s=600, now=clock.now, sleep=sleep)
    assert len(reports) == 1 and reports[0].indexed == 3 and reports[0].unchanged == 1
    assert not reports[0].errors
    assert len(State(tmp_path / "st.json").files) == 4


def test_ingest_keeps_going_on_a_single_bad_file(tmp_path, store, acl):
    """Une erreur propre à un fichier (pas une panne de service) n'interrompt pas l'indexation."""
    from pbkb.ingest import State, run_ingest

    nc = _kb()
    nc.files["/KB/doc1.pdf"] = ("e", b"pas un pdf")
    rep = run_ingest(nc, store, FlakyEmbedder(ok=99), acl, State(tmp_path / "st.json"), ["/KB"], _proc())
    assert rep.indexed == 3 and len(rep.errors) == 1


def test_error_report_groups_by_kind_and_keeps_history(tmp_path):
    import datetime as dt

    from pbkb.cli import write_error_report

    errors = [
        "/KB/a.pdf: Client error '404 Not Found' for url 'https://cloud/remote.php/dav/files/x/a.pdf'",
        "/KB/b.pdf: Client error '404 Not Found' for url 'https://cloud/remote.php/dav/files/x/b.pdf'",
        "/KB/vide.pdf: Cannot open empty stream",
    ]
    for i in range(3):
        path = write_error_report(tmp_path, "3 fichiers vus", errors, keep=2,
                                  now=dt.datetime(2026, 12, 12, 5, 50 + i))
    text = path.read_text()
    assert path.name == "ingest_errors.txt" and "05:52" in text
    assert "    2  Client error '404 Not Found'" in text
    assert "    1  Cannot open empty stream" in text
    assert "  /KB/vide.pdf: Cannot open empty stream" in text
    assert sorted(p.name for p in (tmp_path / "journal").iterdir()) == [
        "erreurs-20261212-0551.txt", "erreurs-20261212-0552.txt"]


def test_error_report_without_errors(tmp_path):
    from pbkb.cli import write_error_report

    assert "Aucun fichier en erreur." in write_error_report(tmp_path, "ok", []).read_text()


def test_wait_ready_attend_le_modele_de_nuit():
    from pbkb.cli import wait_ready

    clock = {"t": 0.0}
    calls = []

    def probe():
        calls.append(clock["t"])
        if clock["t"] < 90:
            raise ConnectionError("502 modèle en chargement")

    def sleep(s):
        clock["t"] += s

    assert wait_ready(probe, until=600, every=30, now=lambda: clock["t"], sleep=sleep)
    assert calls == [0, 30, 60, 90]
    clock["t"] = 0.0
    assert not wait_ready(lambda: (_ for _ in ()).throw(ConnectionError("x")), until=100, every=30,
                          now=lambda: clock["t"], sleep=sleep)
