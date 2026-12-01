Trigger recovery only when ALL are true for ≥15 seconds:
  1. Kernel PPS device exists
  2. Kernel PPS sequence is advancing and event age <2.5 s
  3. NMEA reach == 0
  4. NMEA LastRx >10 s

Action:
```bash
	sudo systemctl restart gpsd.service
	sleep 5

	timeout 8 ntpshmmon
	gpspipe -w -n 15
	chronyc sources -v
```

Then:
  wait up to 120 seconds for NMEA and PPS reach/freshness to recover

Safety:
  cooldown ≥10 minutes
  maximum 3 attempts/hour
  log every attempt and result
  escalate instead of retrying indefinitely


