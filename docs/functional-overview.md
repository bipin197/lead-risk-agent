# Lead-Time Risk Agent: Functional Overview

*For procurement, materials and project-controls readers. Last updated 28 Nov 2026.*

## What it is

The Lead-Time Risk Agent reviews a project's open material demands and tells you which items will probably arrive after they are needed, why, and what to do about it. It works like a junior materials analyst: it pulls the records, checks each supplier's delivery track record, looks for stock that could cover a gap, and drafts mitigations. A person approves or rejects every proposed action before it is recorded.

It is built for procurement, expediting, materials management and project-controls teams. An AI model decides what to look into and writes the report. It uses Claude by default and can be switched to another vendor's model in the settings, though the instructions were tested with Claude. Every date and number comes from fixed calculation rules, never from the AI's own arithmetic.

Today it runs on **sample piping data** (valves, pipe, fittings, flanges, gaskets, bolting) for a made-up project, PRJ-ALPHA. Other material domains, such as electrical, can be added later without changing how it works.

## The problem it solves

Late materials are usually visible in the data weeks before they hit site, but nobody has time to check every line. The tool targets five common ways that happens:

- **Promised dates that won't be met.** The PO shows a comfortable date, but this supplier has delivered this kind of item about six weeks late in the past.
- **Long-lead items already late.** High-pressure or duplex valves whose promised date is already after the need-by date.
- **Spec revisions that restart the clock.** A design change (for example 300# to 600#) cancels the original order, and the re-order cannot arrive in time.
- **Items nobody ordered.** No PO yet, and it is now too late to order and receive in time, even though suitable stock may be sitting in a warehouse.
- **Split orders.** Part of the quantity is on one PO and part on another, or part is not ordered at all. Any late part makes the whole demand late.

The tool also has to avoid false alarms: an item with little float but a reliable supplier should not be raised.

## What information it uses

The tool reads eight kinds of record. In a live setting these would come from your ERP, procurement and inventory systems; today they come from the sample data.

| Record | What it holds | Why the tool needs it |
| --- | --- | --- |
| Demands | Project, work area, item, quantity, need-by date, notes | What is needed, where and when. Notes reveal spec revisions. |
| Purchase orders | Supplier, quantity on the PO, PO date, promised date, latest supplier ETA, status, notes | What has been ordered and what the supplier says. One demand can have several POs. |
| Suppliers | Name, country | Who is supplying. |
| Supplier delivery history | Past orders by supplier and item type: promised lead time vs actual lead time | Whether a supplier's promises can be trusted. |
| Stock on hand | Item, warehouse, quantity available | Possible substitutes when a supply is late. |
| Item catalogue | Item type, size, pressure rating, material, end connection | What each item is, for lead times and substitution checks. |
| Actions | Mitigations people have approved | A record of what was decided. |
| Market signals | Monthly public data: global supply-chain pressure (NY Fed) and producer prices for valves, fittings and steel pipe (US government data via FRED) | Context on how tight the market is. It never changes a forecast. |

Data comes in through an import step. Only sources on an approved list can be fetched, an AI drafts how each new source's columns fit these records, a reviewer approves that draft in a GitHub pull request before anything is loaded, and every loaded row can be traced back to the file it came from. [Data sources](data-sources.md) lists what was approved and why.

It also uses **domain rules** for piping: typical lead time per item type, extra time for high-rating and duplex items, and which materials may replace which.

## How it works, step by step

A run follows the same loop an analyst would. The AI decides what to look into and how often to go round; the fixed rules do the scanning and all the calculations.

![How a run works: you ask, the rules scan the project, the AI investigates and proposes an action, you approve or reject it, and the AI writes the report](images/how-it-works.png)

The AI can investigate several items at once and go back for more evidence as often as it needs. After each approval or rejection it carries on, until it has enough evidence or reaches the 15-step cap, and then writes the report.

## How it decides an item is at risk

An item is at risk when its **forecast arrival leaves less than 14 days of float** before the need-by date. These are fixed rules, applied the same way every time; the AI does not change them.

1. **Look ahead 120 days.** Only demands needed within the next 120 days are checked, and fully delivered ones are skipped. Both limits can be changed.
2. **Start from the supplier's date.** For each open PO, take the supplier's latest ETA, or the promised date if there is no ETA.
3. **Check it against the supplier's track record.** Look at how late this supplier's past orders for this item type arrived compared with what was promised. Take the lateness that 9 out of 10 of those orders stayed within, and add it to the promised date. If that is later than the supplier's date, use it. With fewer than 3 past orders, use all suppliers' history for that item type.
4. **Forecast anything not yet ordered** as today plus the typical lead time for that item type. Valves rated 900# and above get 45 extra days; duplex material gets 60 extra days.
5. **Take the latest part.** If a demand is split across several POs, or part is unordered, the demand is complete only when the last part arrives, so the latest forecast counts.
6. **Calculate float** = need-by date minus forecast arrival. Below 14 days (the buffer) means at risk. Most-negative float comes first in the list.

The reason given says which rule fired: the supplier's own date is already too late, the date looks fine but history says otherwise, or nothing has been ordered in time.

**Worked example (illustrative numbers).** A gate valve is needed on 9 Feb. The supplier promised 15 Jan, which looks like a comfortable 25 days of float. But 9 in 10 of this supplier's past gate-valve orders arrived no more than 29 days after their promised date, so the forecast arrival is 15 Jan + 29 days = 13 Feb. Float is −4 days, so the item is flagged: "stated date looks fine, but supplier history suggests 13 Feb".

*Why lateness and not total lead time:* tested on 4,587 real purchase orders, adding a supplier's usual lateness to each order's own promise was far more accurate than assuming every order takes as long as the supplier's slowest ones (an average error of 6 days instead of 90). See [Data sources](data-sources.md).

## Mitigations it can propose

The tool can propose six kinds of action, and is told to prefer the cheaper ones first. Each proposal names the demand, the action and the reason, with the evidence behind it.

| Action | When it fits |
| --- | --- |
| Use inventory or a substitute | Suitable stock is already in a warehouse |
| Expedite | The supplier can be pushed to deliver sooner |
| Split the order | An early partial delivery would let work start |
| Alternate supplier | Another supplier can deliver faster |
| Place PO now | Nothing is ordered yet and there is still time |
| Re-sequence work | Nothing can arrive in time, so construction is re-planned around it |

**How substitutes are judged.** A stock item counts as a possible substitute only if all of these hold:

- Same item type, same size and same end connection.
- Same or higher pressure rating. A higher rating is noted, for example "600# vs 300#".
- Same material, or an approved upgrade such as A105 carbon steel to A350 LF2 low-temperature steel. **Any material change is marked as needing engineering approval.**

The sample upgrade list is illustrative. In real use it must come from the project's piping material specification.

## Human control and safeguards

The tool can look at anything, but it cannot change anything without a person's say-so. These are the controls:

- **Every action needs approval.** Each proposal is shown to a person, who approves it or rejects it with a reason. The tool reads the reason and either moves on or proposes something else.
- **Approval only records a decision.** An approved action is saved to the action log. Nothing is sent to a supplier or changed in the ERP.
- **Bad proposals never reach you.** A proposal for an unknown demand, an unknown action type or with no reason is stopped before you are asked.
- **Numbers come from rules, not the AI.** Dates, float and supplier statistics are calculated by the rules above. The AI is told never to do its own date arithmetic.
- **Every claim has a reference.** Each piece of data the tool looks up gets a reference number such as R7. The report must cite it next to each number or fact, e.g. "float is −12 days [R7]".
- **Automatic checks on the report.** The tool warns if the report cites a reference that does not exist, or contains numbers with no reference.
- **A cap on effort.** It stops after 15 steps by default. It then writes up what it found and lists what it could not check, rather than stopping mid-way.
- **A full record.** Every step, lookup and approval decision is logged, so a run can be reviewed afterwards.

## What you get

You use it in a web browser. You type a question in plain English, such as "Which items on PRJ-ALPHA are at risk, and what should we do?", and can adjust three settings: how far ahead to look, the float buffer and the step limit. While it works, the page shows:

- **Activity:** each lookup as it happens, such as "Checking S01's delivery record for gate valves".
- **At-risk items:** a sortable table that fills in as soon as the project is scanned. Late items are red; items inside the buffer are amber.
- **Needs your decision:** each proposed action, with Approve and Reject buttons. A rejection reason goes back to the tool, which may propose something else.

When it finishes you get a written report in four parts:

1. **Summary.** How many items are at risk, and the two or three that matter most.
2. **At-risk table.** One row per item: demand, item, need-by date, forecast arrival, float, main reason and references.
3. **Actions.** Each mitigation proposed and whether it was approved or rejected.
4. **Gaps.** What the tool did not check, so you know where to look yourself.

Every reference in the report, such as R7, is a button: click it to see the exact data behind that statement.

Below the report is a short footer: how many steps the run took, how many actions were approved or rejected, and any warnings about missing references. **Treat a warning as a prompt to verify that line before acting on it.**

The tool does not have to open every item. It ranks by float and focuses on the items most likely to drive the schedule, so bulk items such as gaskets and bolting get little attention unless they are already late.

## Worked examples from the sample data

The sample project has about 270 demands. Most are healthy, and six test scenarios are deliberately planted among them so the right answer is known. The rule-based checks flag exactly the first four scenarios and neither decoy.

| Scenario | What is going on | Should it be flagged? | Good actions |
| --- | --- | --- | --- |
| Slipping supplier (3 items) | 300# gate and ball valves from Valvex Industries. Promised 25 days before need-by, but this supplier's history is 30 to 60 days late. | Yes: history says it will be late | Expedite, alternate supplier, split order |
| Long-lead valve already late | 6" 2500# duplex ball valve from EuroValve. Promised date is 30 days after need-by; PO note says the forging is delayed at a sub-supplier. | Yes: promised date is already late | Expedite, re-sequence work, split order |
| Spec revision | 8" gate valve changed from 300# to 600# in Rev C after HAZOP. Original PO cancelled, re-ordered 10 days ago with a 110-day lead time, needed in 60 days. | Yes: the re-order cannot arrive in time | Expedite, re-sequence work, alternate supplier |
| No PO, stock available | 30 forged 2" 300# fittings needed in 45 days, never ordered; typical lead time is 60 days. The warehouse holds 40 of the same item at 600#. | Yes, with the 600# stock as the substitute | Use inventory substitute |
| Tight but fine (decoy) | 4" check valve from a reliable supplier, promised 25 days before need-by. | No: the supplier has a good record | None |
| Outside the window (decoy) | Ball valve from the slipping supplier, but not needed for 200 days. | No under the 120-day window; yes if the window is widened | None yet |

In the no-PO scenario the warehouse also holds the right fitting in A350 LF2 material, which is offered but marked as needing engineering approval. It also holds 3" fittings, which are correctly ruled out as the wrong size.

Finding these items is the easy part, because the rules do it. The real test is whether the AI explains the right reason, proposes a sensible action and cites its evidence. That will be scored automatically in the next phase.

## Limitations today

This is a working prototype on sample data, not a production tool. Know these limits before relying on its output:

- **Sample project data.** It is not yet connected to an ERP. Public market data and a real public delivery history can be imported, but project demands, POs and stock are still sample data, and lead times, suppliers and material upgrade rules are illustrative.
- **The forecast has only been tested on public data.** The lateness-based rule was chosen after testing it on 4,587 real public purchase orders (health commodities, not piping). That data's promised dates appear to have been revised along the way, so the rule still needs testing on your own order history. See [Data sources](data-sources.md).
- **Piping only.** Other material domains need their own catalogue, rules and guidance.
- **A simple forecast.** It uses the supplier's past lead times only. It ignores shipping status (a shipped item is still judged on history), seasonality, supplier capacity and logistics.
- **Substitutes are not reserved.** It does not check that the stock quantity covers the full need, or that the stock is not already promised to another demand.
- **Approval happens on one screen.** The person running it approves each action there and then, in the browser. The run waits up to 30 minutes for an answer, then treats the action as rejected. There is no approval queue, no notification, no delegation and no login, so it is for one person on their own computer.
- **Approved actions are only recorded.** Nobody is told, and nothing is sent to suppliers.
- **No memory between runs.** Each question starts fresh, and it does not learn from past approvals or rejections.
- **AI quality measured only on sample data.** An automatic check runs the tool on the sample project several times and scores whether it finds the planted items, gives the right reason, proposes an acceptable action, finds the stock substitute and cites its evidence. With improved instructions, the Azure GPT-4.1 model scored full marks on three runs; before the change it skipped the investigation and proposed nothing. Six planted cases cannot prove it right on your data.

## Glossary

| Term | Meaning here |
| --- | --- |
| Agent | An AI that decides its own next step (what to look up, what to propose) inside limits set by people |
| Demand | A requirement for a quantity of an item, in a work area, by a need-by date |
| Need-by date | The date the material must be on site |
| Promised date | The delivery date the supplier committed to on the PO |
| Supplier ETA | The supplier's latest update on arrival, if they gave one |
| Forecast arrival | The tool's own estimate: the later of the supplier's date and what the supplier's history suggests |
| Float | Days between forecast arrival and need-by. Negative means late. |
| Buffer | The minimum float treated as safe: 14 days |
| Look-ahead window | How far ahead the tool checks: 120 days by default |
| Lead time | Days from placing a PO to delivery |
| Track record (90% lateness) | How late, against the promised date, 9 out of 10 of a supplier's past orders arrived |
| Long-lead item | An item with a long lead time, such as valves rated 900# and above, or duplex material |
| Split order | One demand covered by more than one PO |
| Substitute | A different stock item acceptable in place of the one ordered |
| Reference (R1, R2, …) | A tag on each piece of looked-up data, cited in the report as evidence |
