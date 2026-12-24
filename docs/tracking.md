# Tracking satellites

Search for a satellite by name or catalogue number, look at its passes and start. The dish
moves at once to where the satellite will come within reach, waits there, and follows it
until the pass is over. It then stays where it is.

Needed: `site.latitude`, `site.longitude`, an alignment (`orientation.aligned`) and a clock
that is right. A [motion sensor](imu.md) replaces the first three: tracking then begins with an
orientation run if there is no valid one. Low satellites move about 1 deg per second.

## Limits

- **Reach.** Elevation 17 to 44 deg, so a high pass is followed in two parts. The azimuth
  has a dead zone from 355 through 0 to 5 deg; the dish swings round when the satellite is
  within reach again. Low passes are out of reach altogether.
- **Whole degrees.** The dish takes no finer angles. On the simulator it was mostly within
  1 deg of the satellite, against a beam of about 3 deg.
- **Ku band only.** Most low satellites do not transmit there. Tracking points the dish; it
  does not promise a signal.
- The dish is sent to a new whole degree only when the satellite is more than 0.6 deg from the
  last one, and never back to where the satellite has already been. Neither the readings of the
  dish nor those of the motion sensor correct its aim, so noise cannot make it sway.
- The signal and position are not read while elevation moves, as this disturbs the dish.
  They are often missing on fast passes.

## When it ends

- STOP, a fault or a lost connection end it, also while it waits. It never starts again by
  itself, nor after a restart of the service.
- While it waits, at most 24 hours, the dish is free. If it was moved meanwhile, it
  returns to the starting point 30 s before the satellite comes within reach. If it is in
  use then, tracking fails and says so.
- After 10 minutes out of reach a pass counts as over.
- Stopping the tracking lets a move under way end. STOP stops the dish.

## Data

The orbital data comes from [CelesTrak](https://celestrak.org). Only the search text, the
catalogue number or the name of a group is sent, never the location of the site.

Following their usage policy, nothing is downloaded twice within 2 hours, and there are at
most 20 requests an hour. After an error nothing is asked for a while: 2 minutes if the
site cannot be reached, 30 minutes if it is overloaded, 2 hours if it refuses, and twice
as long each time it happens again. Stored data is used meanwhile, with its age.

The cache is in `celestrak` in the data directory, normally at most 4 MB. Orbital data
older than 7 days gives a warning; older than 30 days, it is refused.
