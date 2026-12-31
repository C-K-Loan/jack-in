# CHAIN fixtures: SYNTHETIC transcripts, structure only

Ids and times are made up. The rows carry only what the "continued-in" rule reads: `type`,
`timestamp`, `isSidechain`, `sessionId`, `continuedInSessionId`, `subtype`. No message bodies.

They keep the four shapes measured on real files on 2026-10-04 (two genuine rolls, two sessions that
came back), so a rule that follows too much or too little fails here:

| File | Rows after the marker | Verdict |
|---|---|---|
| `a0000001` (successor `a0000002`) | none | follow |
| `b0000001` (successor `b0000002`) | 2 footer rows without a time, no conversation | follow |
| `c0000001` | 15 conversation rows, marker inside the 64 KiB tail | ignore: conversation rule |
| `d0000001` | 539 conversation rows, marker outside the tail | ignore: window rule |
