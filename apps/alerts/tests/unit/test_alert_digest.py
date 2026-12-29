from faultline_alerts.intake import alert_digest


def test_the_alert_digest_depends_on_the_label_set_and_not_its_order():
    labels = {"alertname": "root-disk-over-85", "grafana_folder": "box", "instance": "box-1"}

    assert alert_digest(dict(reversed(labels.items()))) == alert_digest(labels)
    assert alert_digest({**labels, "instance": "box-2"}) != alert_digest(labels)
    assert alert_digest({**labels, "alertname": "memory-over-90"}) != alert_digest(labels)
