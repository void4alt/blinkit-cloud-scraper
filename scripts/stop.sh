#!/bin/sh
launchctl bootout gui/$(id -u)/com.hotwheels.radar 2>/dev/null || launchctl unload ~/Library/LaunchAgents/com.hotwheels.radar.plist 2>/dev/null
echo "Bot service stopped."
