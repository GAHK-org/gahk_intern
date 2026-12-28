# Feature: Kitchen duties

The dorm's kitchen operates on residents helping at the kitchen.

Working in the kitchen, a resident will earn a certain amount of kitchen duty points (køkkenkryds) for each shift.


## Kitchen duty point account
Implement a ledger based kitchen duty point account for each resident.
Each transaction should be documented (like a bank account). E.g., balance before, amount and balance after (include message that describes reason for transaction).

Kitchen duty points are integers.


## Staying neutral

A resident should aim to have a positive or zero balance.
Each month, all residents should automatically be subtracted 4 points from their account.


### Balance forecast
A resident's account page shows a diagram predicting their balance up to the end of the shift calendar, assuming nothing changes:
- Each shift they hold adds its points when it ends, for the spots they hold. The forecast is conservative: a lone holder of a multi-spot shift is not counted for the free spots, although they are given them if nobody else signs up, as somebody else may. A shift put for sale counts until it is sold; a cancelled shift does not count.
- The monthly charge is subtracted on the 1st of each month: for a month whose alumneliste is published, if they are on it; otherwise if they live here now and their move-out date is not before that month.

It shows the balance now, the lowest point, the balance in 30 days and at the end of the calendar. 30 days is the window in which a shift can no longer be unenrolled from, only sold, so that part of the forecast is binding; beyond it shifts can still be unenrolled freely, so the rest is tentative. The diagram marks where the binding part ends and draws the tentative part dashed.

The diagram has three zones: green (3 points or more), yellow (0 to 2, both included) and red (below 0). Under -6 the red zone turns deeper and hatched, the line turns red, and a banner above the diagram asks the resident to take a shift. On the overview's page for a resident, the banner warns of a dip under -6 only within the binding 30 days; one further out is still the resident's to fix, so only their own page warns of it.
The same steps are available as a table under the diagram.

## Shifts and shift calendar
A shift is taken by one or more residents (amount of spots).
A shift with multiple spots may be taken by the same resident. In this case, the resident will receive the total amount of points for the specifed amount of spots.

The standard week calendar is the following:

Mon-fri:
- Morning duty (6:30 to 7:30, 1 spot), worth 1 point pr. spot
- Midday duty (13:00 to 14:00, 1 spot), worth 1 point pr. spot
- Evening duty (17:30 to 21:00, 2 spots), worth 3 points pr. spot (4 points pr. spot on fridays)

Sat-sun:
- Morning duty (8:00 to 10:00, 1 spot), worth 1 point pr. spot
- Midday duty (13:00 to 14:00, 1 spot), worth 1 point pr. spot
- Evening duty (19:00 to 20:00, 1 spot), worth 1 point pr. spot on saturdays and 2 points pr. spot on sundays

The calendar is available 3 months into the future.

The calendar is public for all residents (including points, who has taken the spots etc...).

Points are awarded by transaction at the time a shift ends.

### Integration to private calendar
When a resident is assigned to a shift, the shift should appear in the residents private calendar (iCal).


## Administration and exceptions
Users with administrative access (administrators or members of the Køkkengruppe) are considered administrators in this context.

Administrators may manually disable specific kitchen shifts in the calendar (only shifts in the future). Include description/reason for why shift is disabled.

Administrators may create special non-reccuring shifts that also appear in the shift calendar (include description of shift, points per spot, amount of spots). Beside the form, the administration page lists the special shifts still to come: the next 90 days in full (time, name, seats taken, points, cancelled ones greyed), the rest after them as a quieter list. In the calendar a special shift is folded to its name, time, points per spot and spots taken out of all, the height of one ordinary slot, so a day with one keeps an ordinary row; opening it shows who has the spots and lets one take a free one.

Administrators may put any current resident on a shift's free spots, and take anyone off a shift, from the shift's page: before it, and up to 45 days after it started (the absence window). Once the shift's points are handed out, a resident put on gets the points at once, and one taken off has everything the shift gave them cancelled by one entry: its points and, if they were marked absent, the absence with its fine. They only fill free spots, never taking spots over from a holder of several; the resident is notified of either. In the calendar, an administrator who clicks a free spot gets the usual take dialog with "Gå til vagten" below it, a link to the shift's page, where everything administrative about it is. Once the shift has ended, no one can take a spot themselves; an administrator's empty spot (in today's row and in Tidligere vagter) then links straight to the shift's page.

Administrators may make manual transactions of points for any user (include description/reason).

If it has been deemed that a resident has not taken their shift, an administrator may mark the shift as "not done/absent". This option is available for shifts occuring in the past 45 days.
A transcation will revert the obtained points plus a fine. By default the fine is equivalent to the amount of points the shift is worth, however, administrators may adjust the fine. An absence registered by mistake may be withdrawn within the same 45 days: what it took (the points and the fine) is booked back, and the resident is notified.
Taking someone off a shift is a correction, not a punishment: no fine. The shift page says so above its list whenever an absence can be registered there, keeps "Fjern fra vagten" a neutral button, and puts a red "Udeblevet…" beside it, in the same order as the explanation, which opens the fine form under the row.

Administrators may change how many points a shift gives per spot, on its page: 0 to 25, both included (also the limit when a special shift is made), e.g. 2 instead of 3 for an evening in a holiday with little to do. It is possible before the shift and up to 45 days after it started (the absence window), and applies to everyone on the shift, those already signed up included. Once the points are handed out, the difference is booked as an entry of its own for each who got them; someone marked absent has had them taken back, so nothing is booked for them and the fine stays, but withdrawing the absence gives them what the shift gives now. Everyone on the shift is notified, with what it did to their account. If the shift has started or someone is on it, "Gem point" asks first, in a dialog that says who is affected. On a shift of the standard week, setting the schedule's own number puts it back.

A shift of the standard week that gives more or fewer points than the schedule says is marked (a special shift is not on the schedule, so it never is): its points are violet with an arrow up or down in the calendar and in the list above it, and on the shift's page, where the schedule's number is written beside them ("normalt 3"), as in the take dialog.

In the kitchen pages a resident's name links to their overview page for those who may open it (administrators and Inspektionen); for anyone else only their own name links, to their account page. Names inside the calendar's slots stay part of the slot, which leads to the shift's page.

Members of Inspektionen may see the overview and every resident's forecast and statement, but nothing else administrative: no special shifts, cancelling, points, absence or manual transactions.

### Overview
An overview page for administrators and Inspektionen, covering everyone on this month's alumneliste:
- Figures: residents, how many are in minus now (and under -6), how many will be in minus in 30 days and at the end of the calendar by the forecast, and unmanned shifts in the next 7 days (and shifts for sale).
- The distribution over the zones now, in 30 days and at the end of the calendar.
- Low balance now: residents on 2 points or less, with their balance now, in 30 days (binding) and at the end of the calendar (tentative), a small forecast diagram and their next shift. A resident who is short in 30 days but fine at the end has booked shifts further out, which they may still drop.
- All residents, lowest balance first: balance now, a small forecast diagram, the balance in 30 days and at the end of the calendar, the shifts they hold and their next shift.

The end of the calendar is named by how far ahead it is ("om 90 dage"), not by its date: it is always 3 months out, so a date only makes the reader count.

Everything tentative (the end-of-calendar figures and the forecast after 30 days) is drawn outlined or dashed, so it is never mistaken for the binding figures.

Each resident links to a page with their forecast, upcoming shifts and statement; administrators also make manual transactions there.

### Residents who have moved out
From the overview, administrators (not Inspektionen) open a list of everyone who has lived here but is not on this month's alumneliste, with when they moved out, their balance and the date of their latest entry; each name links to the resident's page. The most recently moved out come first, 20 to a page. If no move-out date is registered, the last alumneliste they were on says when ("efter nov. 2026"). A search field finds them by name or e-mail across all pages.


## Assignment of shifts
A resident may self enroll on any free spot of a shift until the shift ends, so a spot nobody took can still be filled while the shift runs. Taken within the hour before it starts, or while it runs, there is no regret window.

In the shift calendar a resident's own spots are blue, spots they can take green, spots for sale yellow, and spots they can take over from someone holding more than one green and yellow striped. A free spot reads "Ledig"; one that starts within 72 hours gets a heavy red outline, within 24 hours (or running now) a dark red one with a red halo. A cancelled shift is grey and hatched. The spots of one shift are joined by a small neck, so a pair reads as an 8 on its side: spots of the same kind share one outline in their colour, different ones keep their own.
If the shift is more than 30 days into the future, the resident may unenroll without any consequences.

### Shifts with multiple spots
If a shift is only assigned to a single resident at the time the shift ends, the assigned resident will automatically be assigned to all remaining spots. If a shift has multiple assigned residents, but remaining spots, nothing happens.

If a resident has self-enrolled multiple spots on the same shift, another resident may override assignment and self-enroll in the shift. This shall happen before the shift starts.

### Trading shifts
If a resident has signed up for a shift, but they for some reason wish not to take the shift, they may put up their shift "for sale".

The price is the initial amount of awarded points for the shift. Optionally, the seller may offer up to 3 of their own points in addition if they deem it necessary. These points are subtracted from their account if the shift is traded. This option is switched off for now (services.SALE_BONUS_ENABLED); everything behind it is kept, so it can be switched back on.

The seller may also give a reason ("Årsag"), up to 250 characters, e.g. "Jeg skal til lægen". It is kept on one line and shown under the seller on the shift page, under the offer on the market page (cut off with an ellipsis; the whole text is in its tooltip, as in the calendar slot's), and after the shift in the for-sale notification. It goes when the shift is sold or taken off the market; to change it, take the shift off the market and put it up again.


### Rules page
A page at /koekkenvagter/rules (linked as "Regler" from the market page) explains the rules for residents: the monthly charge and the zones, the standard week with its points and spots, taking, regretting and unenrolling, multi-spot shifts, selling, absence and notifications, and the calendar's colours. Its numbers come from the code's own constants, so it says what the code does.

### Market page
The market page should consist of two parts.
At the top, one list in start order holds every shift put for sale and every free spot within the next 72 hours, in the calendar's colours (yellow for sale, green free, outlined red by how soon), each with its seats as dots, its points in the points box (and a seller's bonus beside it) and a button to take it over from its seller ("Overtag") or to take it ("Tag").
Last, the calendar view, allowing signing up for shifts in the greater future.

### On a phone
No kitchen page scrolls sideways. Up to 700 px wide:
- The calendar (and the history page) has two layouts, chosen with a switch above it ("Skema | Dage") and remembered on the device. In both, the weekend shares the weekdays' columns for morning, midday and evening, and special shifts go on a line under their day.
  - "Skema", the default, is the sheet from a wider screen with one line per day. Each run of weekdays and each weekend has its own head with its times ("Man-fre", "Lør-søn"), which sticks to the top while scrolling until the next one slides over it.
  - "Dage" shows each shift under its own time, with two spots stacked.
- Account entries fold to two lines: the text and the amount, then the date, the kind and the balance after. The balance before is left out.
- The overview's tables fold to the name with the three balances, then the next shift and the number of shifts. The small forecast curves are left out.
- The list of residents who have moved out folds to the name and the balance, then when they moved out and the date of the latest entry.

Between that and a full screen the calendar scrolls sideways inside its own box. On a touch screen "Åbn" on an administrator's empty spot after the shift is always visible, as there is no hover.


## Notifications
Sent under the notification category Køkkenvagter, so each resident chooses in-app, push and vibration on the notification settings page. A notification disappears when the shift it is about has started.

All residents will be notified if:
- A shift is put for sale and the shift takes place within the next 7 days
- There are any unassigned shifts within the next 24 hours

Residents on a shift will be notified if:
- An administrator changes how many points it gives (also after the shift; that one stays until its usual expiry)

All residents with a negative balance will be notified if:
- There are any unassigned shifts within the next 72 hours

All residents with a negative balance under -10 will be notified if:
- There are any unassigned shifts within the next 7 days (notified weekly)

