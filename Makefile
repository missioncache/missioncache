test:
	PYTHONPATH=missioncache-db:mcp-server/src:missioncache-dashboard:hooks \
	python3.11 -m pytest -v --tb=short

test-fast:
	PYTHONPATH=missioncache-db:mcp-server/src:missioncache-dashboard:hooks \
	python3.11 -m pytest -x -q
