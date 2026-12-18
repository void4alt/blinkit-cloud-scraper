#!/bin/sh
echo "=== Service Status ==="
launchctl list | grep hotwheels || echo "Service is not running"
echo "\n=== Process Info ==="
ps aux | grep -i "[p]ython.*main.py" || echo "No python main.py process found"
echo "\n=== Recent Logs ==="
tail -n 20 /Users/apple/hotwheels-radar/data/radar_service.log
