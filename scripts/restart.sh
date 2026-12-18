#!/bin/sh
cp scripts/com.hotwheels.radar.plist ~/Library/LaunchAgents/com.hotwheels.radar.plist
launchctl bootout gui/$(id -u)/com.hotwheels.radar 2>/dev/null || launchctl unload ~/Library/LaunchAgents/com.hotwheels.radar.plist 2>/dev/null
sleep 1
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.hotwheels.radar.plist 2>/dev/null || launchctl load ~/Library/LaunchAgents/com.hotwheels.radar.plist 2>/dev/null
echo "Bot service restarted."
