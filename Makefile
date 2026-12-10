.PHONY: test smoke lint run install backup backups health status logs

test:      ## unit + API tests
	python3 -m unittest discover -s tests -v

smoke:     ## end-to-end test against a throwaway server
	./scripts/smoke.sh

lint:
	ruff check .

run:       ## dev server on :6366 using ./data
	PYTHONPATH=. python3 -m neon.server

install:   ## install/upgrade on this host (systemd)
	sudo ./scripts/install.sh

backup:    ## take a backup now
	sudo systemctl start neon-backup.service

backups:   ## list backups
	sudo ls -lh /var/backups/neon

health:
	neon health

status:
	systemctl status neon neon-backup.timer neon-health.timer --no-pager

logs:
	journalctl -u 'neon*' -f
