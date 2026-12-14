from utils import performance


def test_timing_events_print_only_when_enabled(monkeypatch, capsys):
    performance.record_event("sync", rows=3)
    assert capsys.readouterr().out == ""

    monkeypatch.setenv("PERFORMANCE_METRICS_ENABLED", "yes")
    performance.record_event("sync", rows=3, note="two words\nline", skipped=None)
    assert capsys.readouterr().out == "[perf] operation=sync rows=3 note=two_words_line\n"

    @performance.timed("job")
    def job():
        return 7

    assert job() == 7
    assert capsys.readouterr().out.startswith("[perf] operation=job duration_ms=")
