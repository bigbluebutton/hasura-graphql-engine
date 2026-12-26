-- Added by the BigBlueButton project (https://github.com/bigbluebutton/hasura-graphql-engine):
-- tests the polls of subscriptions on table changes. See BBB-CHANGES.md.
module Hasura.GraphQL.Execute.Subscription.TableNotifySpec (spec) where

import Control.Concurrent.Async qualified as Async
import Control.Concurrent.Extended (sleep)
import Control.Concurrent.STM qualified as STM
import Data.HashSet qualified as HashSet
import Data.UUID.V4 qualified as UUID
import Hasura.Base.Error
import Hasura.GraphQL.Execute.Subscription.TableNotify
import Hasura.Logging qualified as L
import Hasura.Prelude
import Hasura.RQL.Types.Common (SourceName (..))
import Test.Hspec

-- Every poller polls twice at the start: the second time once it knows its tables. The refetch
-- interval is 200 ms, the backup interval 30 s and the minimum interval 20 ms.
spec :: Spec
spec = describe "Polls of a subscription on table changes" do
  it "does not poll by the refetch interval when all the changes are reported" do
    polls <- countPolls users \_ -> pure ()
    polls `shouldBe` 2

  it "polls at once when a table of the query changes" do
    polls <- countPolls users \change -> change (TableChanged "public.user")
    polls `shouldBe` 3

  it "does not poll when another table changes" do
    polls <- countPolls users \change -> change (TableChanged "public.chat")
    polls `shouldBe` 2

  it "groups the changes that arrive within the minimum interval" do
    polls <- countPolls users \change -> replicateM_ 100 $ change (TableChanged "public.user")
    polls `shouldSatisfy` (\n -> n >= 3 && n <= 4)

  it "polls again when a table changes during a poll" do
    polls <- countPollsWith (pure False) users (\_ -> pure ()) \n change ->
      when (n == 2) $ change (TableChanged "public.user")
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
    pending <- STM.newTVarIO False
    polls <- countPollsWith (STM.readTVar pending) users (\_ -> STM.atomically $ STM.writeTVar pending True) \n _ ->
      when (n == 3) $ STM.atomically $ STM.writeTVar pending False
    polls `shouldBe` 3
  where
    users = Right $ QueryReads (HashSet.singleton "public.user") True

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
  let listen change = do
        STM.atomically $ STM.putTMVar changeVar change
        change AnyTableChanged
        sleep (milliseconds 300)
        report change
        forever $ sleep (seconds 60)
  runPoller isPollPending queryReads listen \n -> do
    change <- STM.atomically $ STM.readTMVar changeVar
    -- the first poll waits for the listener to be connected
    when (n == 1) $ sleep (milliseconds 50)
    onPoll n change

runPoller ::
  STM.STM Bool ->
  Either QErr QueryReads ->
  ((TableChange -> IO ()) -> IO ()) ->
  (Int -> IO ()) ->
  IO Int
runPoller isPollPending queryReads listen onPoll = do
  notify <- newTableNotify (milliseconds 20) (seconds 30)
  pollerId <- UUID.nextRandom
  polls <- STM.newTVarIO (0 :: Int)
  let source = TableChangeSource {tcsReads = pure queryReads, tcsListen = fmap Right . listen}
      logger = L.Logger $ const $ pure ()
  Async.withAsync
    ( withTableNotify logger (Just notify) SNDefault pollerId (Just source) isPollPending \waitForNextPoll ->
        forever do
          n <- STM.atomically $ STM.stateTVar polls \n -> (n + 1, n + 1)
          onPoll n
          waitForNextPoll (milliseconds 200)
    )
    (const $ sleep (seconds 1))
  STM.readTVarIO polls
