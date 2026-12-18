#!/bin/sh
cp scripts/com.hotwheels.radar.plist ~/Library/LaunchAgents/com.hotwheels.radar.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.hotwheels.radar.plist 2>/dev/null || launchctl load ~/Library/LaunchAgents/com.hotwheels.radar.plist 2>/dev/null
echo "Bot service started."
