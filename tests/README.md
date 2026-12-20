# Tests

```
pip install -r tests/requirements_test.txt
pytest tests/
```

`test_api.py` and `test_parse.py` are pure-logic and run without Home Assistant.
`test_config_flow.py` and `test_coordinator.py` use
`pytest-homeassistant-custom-component` (a Home Assistant test harness).

All values are fake placeholders. No test performs any network call, hits the
Lazuz API, or sends an SMS.
