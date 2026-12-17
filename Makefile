.PHONY: test smoke eval-triage lint run install backup backups health status logs

test:      ## unit + API tests
	python3 -m unittest discover -s tests -v

smoke:     ## end-to-end test against a throwaway server
	./scripts/smoke.sh

eval-triage:  ## golden-set eval of the neon-feedback skill: runs `claude -p` (costs API calls; skips without claude)
	python3 scripts/eval_triage.py $(EVAL_ARGS)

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
