def pytest_configure(config):
    config.addinivalue_line(
        "markers", "postgres: requires a disposable PostgreSQL database"
    )
