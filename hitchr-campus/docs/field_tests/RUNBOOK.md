# Field test runbook (two phones)

You are testing **rolling interception**: a rider waits by the road, a pilot drives towards them, the app
tells the pilot about the rider while there is still time to stop, and they meet using a 4-digit PIN.
You need about an hour, two Android phones, and one vehicle (bike, scooter or car).
Site-specific notes (where to wait, which roads) are in `docs/field_sites/`.

**Safety first.** The pilot never touches the phone while moving. The pilot pulls over before tapping
anything, and a passenger or the voice prompt does the rest. Wear a helmet on two-wheelers.

## 1. Setup (10 minutes, before you leave)

**Laptop (the developer, or whoever runs the server):**

1. Open PowerShell in `hitchr-campus\backend` and run:
   `powershell -ExecutionPolicy Bypass -File scripts\field_test.ps1`
   It generates an access key and prints it. To choose your own, add `-AccessKey "<key>"` (at least 12
   characters).
2. It prints a link like `https://something.trycloudflare.com/field`. Send that link and the access key
   to both testers. The link changes every time the script restarts.
3. Keep the laptop online, on the charger, with the **lid open** until the test is over. The script keeps
   the PC from sleeping while it runs, but closing the lid can still put it to sleep. The API writes its
   logs to `~/.hitchr-dev/api-field.err.log` (startup and errors) and `api-field.out.log` (requests), not
   to the window, so clicking or selecting text in the window can't pause the server.

**The access key lets its holder sign in as any phone number; share it only with the testers.** Send it
directly to each tester, not in a group chat, and use a new key for every test day.

**Ending sessions (revocation).** A login stays valid for 2 days, even after the script stops, and
survives a key change: changing the key only stops *new* logins. To sign everyone out at once (a phone
was lost, or the key reached someone else), press Ctrl+C and restart with a new key and `-RotateSecret`:
`powershell -ExecutionPolicy Bypass -File scripts\field_test.ps1 -RotateSecret`
This replaces the signing secret (`~/.hitchr-dev/field_jwt_secret.txt`), so every existing login stops
working and testers see "Session expired - please log in again".

**Both phones:**

1. Open the link in **Chrome**. Allow **Location** when asked, and choose "Precise" if offered.
2. Log in with your own mobile number and the access key. The login code fills in by itself.
3. Enter your first name.
4. Charge to at least 60%. Turn Location on, and turn Battery saver off.
5. Check the GPS badge at the top right. It should turn green (+/-20 m or better) within a minute
   outdoors.

**Pilot phone extras:**

- Mount the phone where you can see it without holding it (handlebar or dashboard mount).
- Keep the Hitchr tab open and in front. Don't switch apps. The app asks Chrome to keep the screen on while
  you're live. If a yellow "The screen may turn off" banner appears, Chrome refused: set the phone's screen
  timeout to 10 minutes and turn Battery saver off. With the screen off, GPS stops and riders stop seeing you.
- Tap **Enable voice prompts** after going live. The phone says "Voice prompts on". Turn the media volume up.
  **After any reload, tap Enable voice prompts again**: Chrome forgets it.

## 2. Main test: a normal pickup

| Step | Rider | Pilot |
|---|---|---|
| 1 | Stand by the road where students usually wait. Tap **I need a ride**, pick a destination 1-2 km away in the pilot's direction (from the list, or tap the map). | Park 1-2 km before the rider, on the same road, facing the rider. Tap **I'm driving**, pick a destination at least as far as the rider's destination (at least 1.5 km past the rider), choose seats and vehicle. Your live session ends by itself within 200 m of your destination, which would cancel a pickup that hasn't happened yet. |
| 2 | Tap **Find pickup**, then **Wait here** on the first option. | Tap **Go Live**, then **Enable voice prompts**. |
| 3 | Watch **Pilots approaching**. The pilot should appear with an ETA. | Drive normally towards the rider. |
| 4 | | When the phone says "Rider waiting ... metres ahead", **pull over safely**. Wait until the badge says **STOPPED**, then tap **Accept**. |
| 5 | The screen switches to the ride and shows a big **PIN**. Watch the pilot's dot come closer on the map. | Ride to the pickup and stop next to the rider. Tap **I've arrived** if it doesn't switch by itself. |
| 6 | Show the PIN to the pilot. | Type the rider's PIN and tap **Confirm PIN**, then **Start ride**. |
| 7 | Ride about 1 km. | Ride about 1 km, stop safely, and tap **End ride**. |
| 8 | Enter a contribution (UPI, cash or waive) and send it. Then rate the pilot. | Rate the rider. |

## 3. Variants (run each once, after the main test)

**A. Drive past without stopping.** Rider waits as before. When the prompt comes, the pilot keeps driving
past the rider without stopping or tapping. Expected: the request disappears once the pilot passes. The
rider's screen shows the pilot under "Why some pilots dropped off". The rider stays waiting.

**B. Accept, then cancel.** The pilot accepts as in the main test, then taps **Cancel ride** before
meeting. Expected: the rider goes straight back to waiting at the same spot and can be offered to the next
pilot.

**C. Try to accept while moving (optional, passenger only).** A passenger taps **Accept** while the
vehicle is moving. Expected: "Pull over first - you must be stopped to accept".

## 4. What to note (write it down or say it into a voice note)

- Where you were and the time, for each prompt, accept, meeting and ride end.
- **Was the prompt early enough** to pull over safely? About how far from the rider was the pilot?
- Did the voice say the right place? Was it loud enough?
- Did the pilot's dot on the rider's map move smoothly, or jump or freeze?
- Anything confusing, slow or wrong. Screenshots help.
- Any red error message, word for word.

## 5. At the end: copy the log (both phones)

1. Scroll to the bottom and open **Field log**.
2. Tap **Copy log**.
3. Paste it into a WhatsApp or email message to the developer, one message per phone, with your notes.

If something breaks mid-test, copy the log **before** reloading. Reloading is safe afterwards: the app
picks up where you were (live, waiting, in a ride, or rating a finished ride). The pilot then taps
**Enable voice prompts** again.

## Troubleshooting

| Problem | Fix |
|---|---|
| "Location permission denied" | Chrome > lock icon next to the address > Permissions > Location > Allow. Reload. |
| GPS badge red or "s old" | Go outdoors, away from tall buildings. Turn Location off and on. Keep the tab in front. |
| "You're offline" on the pilot phone | The live session ended (no GPS for 2 minutes, or you came within 200 m of your destination). Go Live again, with a destination further away if needed. |
| "Already done - screen updated" | A tap went through but the reply was lost on a weak network. Nothing to do. |
| "You already declined ... can't be matched again" under a rider | The same live session is never asked about that rider twice. Go offline and Go Live again to retry. |
| "GPS stopped reaching the server for 2 min" during a ride | The pilot's live session ended, so the ride distance is no longer counted. Finish the ride and tap **End ride** when you arrive. Note it for the developer. |
| "No connection to the server" | Check mobile data. If it keeps happening, the laptop may have slept (lid closed?) or the link changed. Ask for the new link. The laptop can check `~/.hitchr-dev/api-field.err.log` (after a restart, the previous run's is `api-field.err.prev.log`). |
| "Wrong access key" | Retype the key exactly, including capitals. |
| "Session expired - please log in again" | Logins last 2 days, and the organiser may have signed everyone out. Log in again with the current key. |
| No prompt ever arrives | The pilot must be on the same road, heading towards the rider, and the rider's destination must be in the pilot's direction. Prompts come 45 s to 4 min before reaching the rider. |
