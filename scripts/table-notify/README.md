# Subscriptions driven by table changes (experimental, optional)

By default every subscription runs its query again and again: every
`HASURA_GRAPHQL_LIVE_QUERIES_MULTIPLEXED_REFETCH_INTERVAL` (live queries) or
`HASURA_GRAPHQL_STREAMING_QUERIES_MULTIPLEXED_REFETCH_INTERVAL` (streaming). With this option the
engine runs it when a table it reads changes, and otherwise only every 10 seconds, as a backup.

It has two parts, both needed. BigBlueButton itself does not change.

1. The triggers, which tell the engine what changed. On a BigBlueButton server:

       sudo -u postgres psql -d bbb_graphql -f install-triggers.sql

2. The engine's option, in `/etc/default/bbb-graphql-server` (or the container's environment):

       HASURA_GRAPHQL_SUBSCRIPTIONS_TABLE_NOTIFY_MIN_INTERVAL=100

   It is the least time, in milliseconds, between two runs of the same query. Then restart
   `bbb-graphql-server`.

A notification has the table and the meeting, so only the subscriptions of that meeting run. The
meeting comes from the column `"meetingId"`; a change in a table without it is for all the
meetings, and one in a breakout room is also for its parent meeting.

When changes do not stop, for instance while many users join, a query slows down to its refetch
interval, so changes do not cause more work than without the option. New subscribers still get
their first result at once.

The 10 seconds are `HASURA_GRAPHQL_SUBSCRIPTIONS_TABLE_NOTIFY_BACKUP_INTERVAL=10000`. The refetch
intervals stay as they are: they still apply to the subscriptions that cannot depend on
notifications alone, which the engine finds by itself:

- those that may have a new result as time passes, without any write (for instance "is typing",
  which expires after 5 seconds). Streams that only stop returning expired rows are not in this
  case, as a stream never sends that a row is gone;
- those that read a table without the triggers. So with the option set and no triggers, for
  instance after an upgrade created the database again, everything works as without the option;
- all of them, while the engine is not connected to receive the notifications, and any whose last
  run failed.

A table or a clock used only inside an SQL function is not seen.

To go back, remove the option, restart the engine and run `uninstall-triggers.sql`.
