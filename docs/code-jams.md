# Code jams

How the jam admin and the bot's `/jam` commands fit together, and what to
watch for when running one.

## Setup

Jams are managed at `/admin/bot/guilds/<guild id>/jams` (sidebar link
"Code Jams"). Creating or editing a jam creates nothing in Discord. The
Discord pieces come in two sets, made at two times.

**The shared pieces** are made by the "Set up channels and role" button on the
Code Jams list page. It needs no jam, so it can be pressed before the first
one exists:

- a `Code Jams` category;
- `#jam-news`, where members can read and only the bot and server admins post;
- `#jam-chat`, for talk and for team threads;
- a `#jam-showcase` forum;
- a `Jammer` role with no permissions, pinged with jam news.

The page lists each piece as Ready or Missing. The button makes only what is
missing and is safe to press again; once everything is there it reads "Check
channels and role". Errors from Discord are shown on the page.

**A jam's own pieces** are its two showcase tags, one for the jam and one for
its year. They are made when the jam starts: that is its launch.

### Launch

When a jam's start time passes, the bot asks the web app to launch it. This
happens within about a minute of the start. The launch:

1. makes any shared piece that is still missing;
2. makes the jam's two showcase tags;
3. marks the jam launched, and releases its launch message if it has one.

A launch happens once. If a step fails, the reason is kept on the jam's page
and the launch is tried again every minute for as long as the jam is on (until
its last date). Nothing is posted until it works. The jam's page shows the
launch as Not yet, Launching, Failed (with the reason and the time of the last
try) or Done.

"Finish setup" on the jam's page runs the same step by hand. Before the start
it makes the tags early and launches nothing. After the start, a run that
leaves nothing missing is the launch, so it is the way to retry at once after
fixing a problem. The automatic launch and the button cannot run for the same
server at the same time; whichever is second finds the work done.

A jam that ended without ever launching is not launched automatically. "Finish
setup" still launches it, but its launch message is not posted: it shows as
failed, too late to send.

Between the start and the launch the jam has no tags. Entries posted then are
recorded as usual and tagged by the bot's next check after the launch. The bot
does this for an hour after the launch and then stops, so a tag a moderator
takes off a post later stays off. A post an administrator removed from the jam
is not tagged.

Moving the start of a jam whose launch failed clears the failure: the page
shows the new start as not yet reached, or as launching, and the next check
tries again without waiting.

**A jam created with a start time already in the past launches on the next
check, within a minute, and posts its launch message then, with the ping.**
The same goes for editing a jam's start into the past. Leave the launch
message empty if that is not wanted.

### Launch message

The jam's create and edit form has an optional "Launch message". It is posted
once in `#jam-news`, with the `Jammer` ping, when the jam launches: after the
tags are made, never before. Empty means no message.

- Until the launch it follows the jam's start time: edit the dates and it
  moves with them. It can be changed or removed on the jam's edit form.
- If the launch fails for a while, the message waits and is posted when the
  launch works, however late that is. (An ordinary scheduled message is
  dropped when it is more than 6 hours late; the launch message counts its 6
  hours from the launch, not from the start.)
- Once posted, or while the bot is posting it, it cannot be changed or
  deleted. Before that it can be deleted from the jam's message list as well
  as on the form. A jam that launched without one cannot be given one
  afterwards; schedule an ordinary message instead.
- It is listed with the jam's scheduled messages, marked "Launch message",
  with its state. If Discord refuses the post it shows as failed there, with
  the reason and the same "Send now" as any message.

The launch message is stored as a jam message with `kind` `launch` (not a
column on the jam), so it is claimed, posted exactly once, retried and
reported by the same code as scheduled messages. Each jam can have one.

A channel named in the text as `#jam-chat` is posted as a link to that
channel. This goes for the launch message and for every scheduled message.
The name must be the channel's whole name. These stay as typed:

- a name that no channel has, or that two channels share;
- code: anything between backticks, single or double, on one line or over
  several, and a fenced block;
- a web address (`https://…`), and a `#` straight after `/`, `=`, `-`, a
  letter or a digit, which is how the end of an address looks.

A link is longer than the name, so a message close to Discord's 2000
characters is posted as typed instead.

Jams that had already started when this was deployed count as launched. They
are not launched again and get no launch message.

**Rolling back.** Only the web app from this version on holds a launch message
until the launch. Two things to know before going back past it:

- A web app from before this version treats a launch message as an ordinary
  scheduled message. It hands it to the bot as soon as the jam's start time
  passes, whether or not the launch has run. If a jam with a pending launch
  message is about to start, delete the message or expect it at the start.
- Downgrading the migration `d9f3b7a1e6c2` drops the `kind` column, so every
  launch message becomes an ordinary scheduled message and stays one after
  upgrading again. Such a jam could then be given a second launch message on
  its form, and both would post. After a downgrade and upgrade, delete the
  old message from the jam's list before adding a launch message.

### Reuse

Setup reuses a piece that already exists instead of making a second one:

- a channel is reused when it has the same name and type and sits inside the
  `Code Jams` category. A channel of that name anywhere else is ignored. A
  reused channel keeps its own permissions; setup changes nothing on it;
- a `Jammer` role is reused only when it grants no permissions. If the server
  has a `Jammer` role that grants any, setup reports an error and makes no
  role: rename that role or clear its permissions, then run setup again;
- the showcase can be a forum the server already has. Pick it under "Showcase
  forum" on the Code Jams list page and setup makes no `#jam-showcase`;
- a showcase tag of the same name is reused, so a jam whose tags already exist
  launches without making any.

### Bot permissions

The bot needs these permissions. A bot with Administrator has all of them.

| Where | Permission | Used for |
|---|---|---|
| Server | Manage Channels | Setup makes the category and the jam channels. |
| Server | Manage Roles | Setup makes the `Jammer` role, and `/jam subscribe` gives it. |
| `#jam-news` | View Channel | Jam messages are posted here. |
| `#jam-news` | Send Messages | Jam messages are posted here. |
| `#jam-news` | Mention @everyone, @here and All Roles | A jam message pings the `Jammer` role, which members cannot mention. |
| `#jam-chat` | View Channel | Jam messages and team threads. |
| `#jam-chat` | Send Messages | Jam messages are posted here. |
| `#jam-chat` | Mention @everyone, @here and All Roles | A jam message pings the `Jammer` role. |
| `#jam-chat` | Create Private Threads | `/jam team` makes a private thread for each team. |
| `#jam-chat` | Send Messages in Threads | The bot adds members to a team thread and posts notices in it. |
| `#jam-chat` | Manage Threads | The bot adds members to a team thread (members cannot invite to it), locks it when submissions close or its last member leaves, and removes one that could not be finished. |
| Showcase forum | View Channel | The bot reads the entries. |
| Showcase forum | Manage Channels | The launch adds the jam's two tags to the forum. |
| Showcase forum | Manage Threads | The bot puts the jam's tags on each entry (the tags are moderator-only). |
| Showcase forum | Read Message History | The bot finds entries it missed and counts reactions. |
| Showcase forum | Manage Permissions | The launch opens the forum for new posts, and it is closed when submissions close (see "The showcase forum between jams"). |
| Showcase forum | Create Posts | The same step. The bot does not post in the forum; Discord lets it change this permission for `@everyone` only under the rule below. |

The bot's own role must also be above the `Jammer` role in the server's role
list, or Discord refuses to give the role. This holds for a bot with
Administrator too.

Without Manage Threads, entries go untagged. Without the mention permission,
jam news posts but pings nobody. Neither shows an error in Discord.

**Checking them.** "Bot permissions" on the Code Jams list page has a "Check
permissions" button. It reads the server's roles and channels from Discord
and shows each row of the table as OK or Missing, and each Missing row says
what to change in Discord. The check changes nothing in Discord, and the page
makes it only when the button is pressed.

- The bot's permissions are worked out as Discord does: the `@everyone`
  role's and the bot's roles' permissions, then in each channel the
  `@everyone` overwrite, the overwrites of the bot's roles, and the overwrite
  for the bot itself. A category's settings do not count for a channel in it.
- A channel that does not exist yet is checked against the bot's server
  permissions, and the page says so. Check again after setup.
- Before setup has stored anything, the check looks at what setup would pick
  up: a category named `Code Jams`, a channel of the right name and kind inside it,
  and a `Jammer` role that grants no permissions. A channel found this way
  says so. A `Jammer` role that grants permissions is one setup refuses to
  use, and the role row is Missing until it is renamed or cleared.
- "Create Posts" in the showcase forum is about changing it for `@everyone`,
  not about the bot posting. Discord lets a bot change a permission in a
  channel's settings only if the bot has that permission in the server or in
  the channel's category, or the channel allows the bot "Manage Permissions"
  by name. What the forum's own settings do to "Create Posts" does not count,
  so a closed forum does not make the row Missing. The row is OK when the
  bot's role has Send Messages in the server (the same permission; a forum
  calls it "Create Posts") or in the `Code Jams` category, or the forum allows the
  bot's role "Manage Permissions".
- Two rows are OK without the permission when it is not needed now, and say
  why: "Manage Channels" in the server once the category and all three
  channels exist, and the mention permission when the `Jammer` role is set so
  anyone can mention it.
- When the forum's or a channel's entry for the bot itself denies a
  permission, the row says to change that entry. It is applied after the
  roles', so allowing the permission for the bot's role would not help.
- If Discord cannot be read, the section shows the reason and the rest of the
  page works as usual.

The table is `NEEDS` in `smarter_dev/web/jams/permission_check.py`; a test
keeps the two the same.

One jam is open at a time, and the next jam reuses the same channels and role.

### The showcase forum between jams

The showcase forum takes new posts only while a jam is taking entries: from
its start until submissions close. The launch opens it and the end of
submissions closes it, both by themselves.

"Closed" means `@everyone` is denied "Create Posts" on the showcase forum. In
a forum that permission is Send Messages; replying is a different one, "Send
Messages in Threads and Posts", and is never touched, so members can still
reply to the entries that are there. Opening and closing change that one
permission of `@everyone` on that one forum. The other permissions of
`@everyone`, and every other role's or member's settings, stay as they are.

**Opening.** As its last step, once the tags exist, the launch takes the deny
off. The permission becomes neutral, not allowed, so the server's roles decide
as they do in any channel. A forum that is not closed is left alone. It is a
launch step like the others. If Discord refuses, the reason is kept on the
jam's page, the launch message is held, and the launch is tried again a minute
later. "Finish setup" opens the forum too, but only while the jam is taking
entries.

**Closing.** When a jam's submission deadline passes and no other jam in the
server is taking entries, the web app adds the deny, within about a minute.

- With two jams that overlap, the forum stays open until the later one's
  deadline. A jam that has started counts even if its launch has not worked
  yet.
- It is done once per deadline. If an administrator opens the forum again
  afterwards, it stays open until the next jam's deadline.
- Only a jam that launched closes the forum. A server whose jams never
  launched is left alone, and so is a server with no showcase forum.
- A forum that is already closed is not written to. If `@everyone` was
  explicitly allowed "Create Posts" there, that allow is removed, because
  Discord lets an allow win over a deny in the same place. The next launch
  leaves it neutral.
- If Discord refuses, nothing else is affected: launches, messages, team
  closing and vote counting go on. The reason is in the web app's log (`guild
  <id>: Closing the showcase forum for new posts: ...`) and it is tried again
  every 5 minutes until it works. To close it by hand meanwhile, deny
  `@everyone` "Create Posts" on the forum; the next try then finds it closed
  and stops.
- Moving a jam's deadline later after the forum closed does not open it. Press
  "Finish setup" on the jam, or remove the deny by hand. The forum closes
  again when the new deadline passes.
- Jams whose deadline had already passed when this was deployed do not close
  anything.

**What the bot needs.** Manage Permissions in the showcase forum. Discord also
lets a bot change a permission there only if the bot has it in the server or
in the forum's category, or the forum allows the bot "Manage Permissions" by
name. The deny on `@everyone` takes "Create Posts" from the bot in the forum
as well, which does not matter for this. The sure way is to give the bot's
own role (or the bot member) "Create Posts" and "Manage Permissions" on the
showcase forum. A bot with Administrator needs neither.

**How it runs.** The bot's half-minute poll (`POST /api/jam-launches/run`)
runs the launches and then the closing, both in the web app and both under
the same per-server lock, so a forum is never closed just after another jam's
launch opened it. The answer lists each close under `showcases`. Two columns
on the jam keep track: `showcase_closed_at` (done for this jam) and
`showcase_close_tried_at` (the last try).

Deploys: the web app and the bot do not restart at the same moment. A bot
that cannot reach the launch step (an older web app, an error, a timeout)
logs it and still posts scheduled messages. An older bot never asks for
launches, so jams and launch messages wait until the new bot runs; scheduled
messages are not affected. Closing needs no new bot: it rides on the call the
bot already makes.

## Commands

- `/jam subscribe` and `/jam unsubscribe` give and take the Jammer role.
- `/jam team <name>` makes a private team thread under `#jam-chat`.
- `/jam invite <user>`, used inside a team thread, adds a teammate up to the
  jam's team size.
- `/jam leave` takes the member off their team.

## Teams and entries

A member is on one team per jam. `/jam team` and `/jam invite` refuse a member
who is already on a team, until they use `/jam leave`. They also refuse a
member who has already entered on their own. Teams can be made and changed
only while the jam is open.
When the last member leaves, the team is removed and its thread is locked and
archived.

A post in the showcase forum, made while the jam is taking submissions, is an
entry. The bot tags it and records it for the author's team, or for the author
alone if they have no team. Each team, and each solo member, has one entry:
the first post. A later post stays up but does not count, and the bot says
which post does: in the team's thread, or by DM to a solo member.

Once a team has an entry its members are fixed: `/jam invite` and `/jam leave`
stop working for it. The bot says so in the team thread when the entry lands.

Deleting a showcase post in Discord removes its record. If the team has a
later post, that one becomes the entry.

The jam's admin page lists the teams with their members, and every recorded
post marked "Entry" or "Extra post". "Remove entry" stops counting a post and
leaves it in Discord; use it when a team wants a later post to count instead.
Removing a team's only post unlocks the team again. A removed post is listed
under the entries with a "Restore" button, which counts it again. A post is
not restored if its author has since joined or left a team, because they
would be entered twice.

Only threads made by `/jam team` after this feature went live are teams. A
team thread made before that has no team record: its members count as solo
until they run `/jam team` again.

## When submissions close, and results

Every ten minutes the bot asks the web app what each jam needs.

**Missed posts.** While a jam is open, the bot looks through the showcase
forum for posts it never recorded, for example ones made while it was
restarting. It records and tags them as if it had seen them when they were
posted, using the time Discord says the post was made. Only posts made
between the jam's start and its close count.

**Closing.** After submissions close the bot looks for missed posts one last
time. Then it posts a notice in every team thread and locks the thread. The
notice names the team's entry, or says the team did not post one, and says
when voting ends. If a thread cannot be locked the bot tries again on its next
round. The admin page shows "Team threads locked" once every team is done. A
jam that closed more than seven days ago without this happening is left alone.

**Results.** An entry's score is the number of reactions on the first message
of its post when voting ends, exactly as Discord shows them. Every emoji
counts and nothing is left out. Ties go to the entry that more different
people reacted to. Entries level on both share a place and are marked "Tied".

After voting ends the bot counts once and the jam's admin page shows the
Results table: place, entry, reactions, and people who reacted. "Count again"
throws the counts away, and the bot counts again within ten minutes using the
reactions as they are then.

Things to know:

- The bot needs Read Message History in the showcase forum to count. If any
  post cannot be read, nothing is saved and the whole count is tried again.
- The count runs on the bot's first round after voting ends, so reactions
  added in those last minutes are included.
- The count waits for the team threads to be locked. If that keeps failing,
  results appear seven days after submissions closed.
- Super reactions count as reactions, but the people who left them are not in
  "people who reacted".
- A post deleted in Discord before the count is dropped. A post whose first
  message was deleted scores zero.
- Do not move a jam's dates after its submissions have closed. The closing
  notice and the count each run once.

## Team threads are private: keep handlers off `#jam-chat`

A team is a private thread under `#jam-chat`. Setup denies `@everyone`
Create Private Threads there and allows it for the bot, so a team thread comes
only from `/jam team`.

The bot passes a message posted inside a thread to the handlers set on the
thread's parent channel (`smarter_dev/bot/plugins/handler_events.py`). A
handler or agent set on `#jam-chat` therefore also receives messages from
every private team thread, and its `thread_create` trigger sees team names. A
handler that quotes, summarises or logs what it reads would expose a team's
private work.

Until parent-channel handlers skip private threads by default:

- do not set a handler or agent on `#jam-chat`;
- before each jam, check the channel's handlers in the admin and remove any.

A `#jam-chat` that setup reused keeps the permissions it had. Setup does not
add the thread permission override to it, so add it by hand: deny `@everyone`
Create Private Threads and allow it for the bot. The same goes for a reused
`#jam-news`: check that members cannot post there.
