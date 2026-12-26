-- Added by the BigBlueButton project (https://github.com/bigbluebutton/hasura-graphql-engine):
-- tests the polls of subscriptions on table changes. See BBB-CHANGES.md.
module Hasura.GraphQL.Execute.Subscription.TableNotifySpec (spec) where

import Control.Concurrent.Async qualified as Async
import Control.Concurrent.Extended (sleep)
import Control.Concurrent.STM qualified as STM
import Data.HashMap.Strict qualified as HashMap
import Data.HashSet qualified as HashSet
import Data.IORef
import Data.UUID.V4 qualified as UUID
import Hasura.Authentication.Session (SessionVariables, sessionVariablesFromMap)
import Hasura.Backends.Postgres.Execute.Subscription (timeMatters)
import Hasura.Base.Error
import Hasura.GraphQL.Execute.Subscription.TableNotify
import Hasura.Logging qualified as L
import Hasura.Prelude
import Hasura.RQL.Types.Common (SourceName (..))
import Hasura.RQL.Types.Subscription (SubscriptionType (..))
import Test.Hspec

-- Every poller polls twice at the start: the second time once it knows its tables. The refetch
-- interval is 200 ms, the backup interval 30 s and the minimum interval 20 ms.
spec :: Spec
spec = describe "Polls of a subscription on table changes" do
  it "does not poll by the refetch interval when all the changes are reported" do
    polls <- countPolls users \_ -> pure ()
    polls `shouldBe` 2

  it "polls at once when a table of the query changes" do
    polls <- countPolls users \change -> change (TableChanged "public.user" mempty)
    polls `shouldBe` 3

  it "does not poll when another table changes" do
    polls <- countPolls users \change -> change (TableChanged "public.chat" mempty)
    polls `shouldBe` 2

  it "groups the changes that arrive within the minimum interval" do
    polls <- countPolls users \change -> replicateM_ 100 $ change (TableChanged "public.user" mempty)
    polls `shouldSatisfy` (\n -> n >= 3 && n <= 4)

  it "polls again when a table changes during a poll" do
    polls <- countPollsWith (pure False) users (\_ -> pure ()) \n change ->
      when (n == 2) $ change (TableChanged "public.user" mempty)
    polls `shouldBe` 3

  it "polls when the listener reconnects, and finds the tables again" do
    polls <- countPolls users \change -> change AnyTableChanged
    polls `shouldBe` 4

  it "keeps the refetch interval when not all the changes are reported" do
    polls <- countPolls (Right $ QueryReads (HashSet.singleton "public.user") False) \_ -> pure ()
    polls `shouldSatisfy` (>= 4)

  it "keeps the refetch interval when the tables are not known" do
    polls <- countPolls (Left (internalError "no tables")) \_ -> pure ()
    polls `shouldSatisfy` (>= 4)

  it "keeps the refetch interval while the listener is not connected" do
    polls <- runPoller (pure False) users (\_ -> forever $ sleep (seconds 60)) (\_ -> pure ())
    polls `shouldSatisfy` (>= 4)

  it "does not wait for the interval when a poll is pending, as for a new subscriber" do
    isPending <- STM.newTVarIO False
    polls <- countPollsWith (STM.readTVar isPending) users (\_ -> STM.atomically $ STM.writeTVar isPending True) \n _ ->
      when (n == 3) $ STM.atomically $ STM.writeTVar isPending False
    polls `shouldBe` 3
  it "polls only the cohorts that a change is for" do
    due <- newIORef []
    polls <- runPollerWith noPending users (reportAfterStart $ \change -> change (TableChanged "public.user" $ meeting "A")) \_ isCohortDue ->
      modifyIORef' due (map isCohortDue [meeting "A", meeting "B", mempty] :)
    polls `shouldBe` 3
    lastDue <- listToMaybe <$> readIORef due
    lastDue `shouldBe` Just [True, False, True]

  it "does not poll when a change is for no cohort" do
    polls <- countPolls users \change -> change (TableChanged "public.user" $ meeting "B")
    polls `shouldBe` 2

  it "slows down to about the refetch interval when the changes do not stop" do
    polls <- countPolls users \change -> forever $ change (TableChanged "public.user" mempty) >> sleep (milliseconds 1)
    -- 5 of the initial credit and one every 200 ms, instead of one every 20 ms
    polls `shouldSatisfy` (\n -> n >= 7 && n <= 13)

  it "keeps the refetch interval while the polls fail" do
    polls <- runPollerWith noPending {pcLastPollFailed = pure True} users (reportAfterStart \_ -> pure ()) \_ _ -> pure ()
    polls `shouldSatisfy` (>= 4)

  it "knows when the time may bring new results" do
    let filterBy condition = ["Sort", "  ->  Seq Scan on public.r", "        Filter: (" <> condition <> ")"]
        expires = filterBy "(r.\"expiresAt\" >= CURRENT_TIMESTAMP) AND (r.id > 1)"
    timeMatters LiveQuery (filterBy "r.id > 1") `shouldBe` False
    timeMatters LiveQuery expires `shouldBe` True
    timeMatters Streaming expires `shouldBe` False
    timeMatters Streaming ("Filter: (NOT r.hidden)" : expires) `shouldBe` False
    timeMatters Streaming ("Filter: (NOT (SubPlan 1))" : expires) `shouldBe` True
    timeMatters Streaming ["Output: (r.\"expiresAt\" >= CURRENT_TIMESTAMP)"] `shouldBe` True
    timeMatters Streaming (filterBy "r.\"startsAt\" <= now()") `shouldBe` True
    timeMatters Streaming (filterBy "r.\"createdAt\" > (now() - '00:00:05'::interval)") `shouldBe` True
    timeMatters Streaming ("Nested Loop Anti Join" : expires) `shouldBe` True
    timeMatters Streaming ("Output: now()" : expires) `shouldBe` True
  where
    users = Right $ QueryReads (HashSet.singleton "public.user") True

noPending :: PollerCohorts
noPending = PollerCohorts {pcSessionVariables = pure [meeting "A"], pcIsAnyPending = pure False, pcLastPollFailed = pure False}

meeting :: Text -> SessionVariables
meeting = sessionVariablesFromMap . HashMap.singleton "x-hasura-meetingid"

-- | How many polls happen in a second, with the changes reported after 300 ms.
countPolls :: Either QErr QueryReads -> ((TableChange -> IO ()) -> IO ()) -> IO Int
countPolls queryReads report = countPollsWith (pure False) queryReads report \_ _ -> pure ()

countPollsWith ::
  STM.STM Bool ->
  Either QErr QueryReads ->
  ((TableChange -> IO ()) -> IO ()) ->
  -- | runs in each poll, given its number
  (Int -> (TableChange -> IO ()) -> IO ()) ->
  IO Int
countPollsWith isPollPending queryReads report onPoll = do
  changeVar <- STM.newEmptyTMVarIO
  let listener change = STM.atomically (STM.putTMVar changeVar change) >> reportAfterStart report change
  runPoller isPollPending queryReads listener \n -> do
    change <- STM.atomically $ STM.readTMVar changeVar
    onPoll n change

reportAfterStart :: ((TableChange -> IO ()) -> IO ()) -> (TableChange -> IO ()) -> IO ()
reportAfterStart report change = do
  change AnyTableChanged
  sleep (milliseconds 300)
  report change
  forever $ sleep (seconds 60)

runPoller :: STM.STM Bool -> Either QErr QueryReads -> ((TableChange -> IO ()) -> IO ()) -> (Int -> IO ()) -> IO Int
runPoller isPollPending queryReads listener onPoll =
  runPollerWith noPending {pcIsAnyPending = isPollPending} queryReads listener \n _ -> onPoll n

runPollerWith ::
  PollerCohorts ->
  Either QErr QueryReads ->
  ((TableChange -> IO ()) -> IO ()) ->
  (Int -> IsCohortDue -> IO ()) ->
  IO Int
runPollerWith cohorts queryReads listener onPoll = do
  notify <- newTableNotify (milliseconds 20) (seconds 30)
  pollerId <- UUID.nextRandom
  polls <- STM.newTVarIO (0 :: Int)
  let source = TableChangeSource {tcsReads = pure queryReads, tcsListen = fmap Right . listener}
      logger = L.Logger $ const $ pure ()
  Async.withAsync
    ( withTableNotify logger (Just notify) SNDefault pollerId (Just source) cohorts \isCohortDue -> do
        n <- STM.atomically $ STM.stateTVar polls \n -> (n + 1, n + 1)
        -- as in a real poller, the time of the first poll is enough for the listener to connect
        when (n == 1) $ sleep (milliseconds 50)
        onPoll n isCohortDue
        pure $ milliseconds 200
    )
    (const $ sleep (seconds 1))
  STM.readTVarIO polls
