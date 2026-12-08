#!/bin/bash
# Finder opens this in Terminal. Keep the outcome visible before the window closes.
installer="$(dirname "$0")/install-web.sh"
if [ -f "$installer" ]; then
  /bin/bash "$installer" "$@"
  status=$?
else
  echo 'The update needs install-web.sh beside this file. Open it from the complete update folder.'
  status=1
fi
if [ "$status" -ne 0 ]; then
  echo 'The translation page update did not finish. Read the message above before trying again.'
fi
if [ -t 0 ]; then
  printf '\nPress Return to close. '
  read -r _
fi
exit "$status"
