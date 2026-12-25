-- Added by the BigBlueButton project (https://github.com/bigbluebutton/hasura-graphql-engine):
-- tests the early polls of live queries on table changes. See BBB-CHANGES.md.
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

spec :: Spec
spec = describe "Early polls of a live query on table changes" do
  it "polls at once when a table of the query changes" do
    polls <- countPolls (Right ["public.user"]) \change -> change (TableChanged "public.user")
    polls `shouldBe` 2

  it "does not poll when another table changes" do
    polls <- countPolls (Right ["public.user"]) \change -> change (TableChanged "public.chat")
    polls `shouldBe` 1

  it "polls when the listener reconnects, as changes may have been missed" do
    polls <- countPolls (Right ["public.user"]) \change -> change AnyTableChanged
    polls `shouldBe` 2

  it "groups the changes that arrive within the minimum interval" do
    polls <- countPolls (Right ["public.user"]) \change -> replicateM_ 100 $ change (TableChanged "public.user")
    polls `shouldSatisfy` (<= 3)

  it "only polls by interval when the tables are not known" do
    polls <- countPolls (Left (internalError "no tables")) \change -> change (TableChanged "public.user")
    polls `shouldBe` 1

  it "polls again when a table changes during a poll" do
    polls <- STM.newTVarIO (0 :: Int)
    withPoller (Right ["public.user"]) (pure False) \changeVar waitForNextPoll -> do
      change <- STM.atomically $ STM.readTMVar changeVar
      STM.atomically $ STM.modifyTVar' polls (+ 1)
      n <- STM.readTVarIO polls
      when (n == 1) $ change (TableChanged "public.user")
      waitForNextPoll (seconds 30)
    STM.readTVarIO polls `shouldReturn` 2

  it "does not make a new subscriber wait for the interval" do
    polls <- STM.newTVarIO (0 :: Int)
    -- stands for a subscriber that arrives after the first poll
    withPoller (Right []) ((== 1) <$> STM.readTVar polls) \_ waitForNextPoll -> do
      STM.atomically $ STM.modifyTVar' polls (+ 1)
      waitForNextPoll (seconds 30)
    STM.readTVarIO polls `shouldReturn` 2

-- | Runs a poller with an interval of 30 seconds for a moment.
withPoller ::
  Either QErr [Text] ->
  STM.STM Bool ->
  -- | one cycle, given the function that reports a change once the listener has it
  (STM.TMVar (TableChange -> IO ()) -> (DiffTime -> IO ()) -> IO ()) ->
  IO ()
withPoller tables hasNewSubscribers cycle' = do
  notify <- newTableNotify (milliseconds 20)
  changeVar <- STM.newEmptyTMVarIO
  pollerId <- UUID.nextRandom
  let source =
        TableChangeSource
          { tcsTables = pure $ HashSet.fromList <$> tables,
            tcsListen = \onChange -> do
              STM.atomically $ STM.putTMVar changeVar onChange
              forever $ sleep (seconds 60)
          }
      logger = L.Logger $ const $ pure ()
  Async.withAsync
    (withTableNotify logger (Just notify) SNDefault pollerId (Just source) hasNewSubscribers (forever . cycle' changeVar))
    (const $ sleep (milliseconds 400))

-- | How many polls happen when the changes are reported after the first one.
countPolls :: Either QErr [Text] -> ((TableChange -> IO ()) -> IO ()) -> IO Int
countPolls tables report = do
  polls <- STM.newTVarIO (0 :: Int)
  withPoller tables (pure False) \changeVar waitForNextPoll -> do
    STM.atomically $ STM.modifyTVar' polls (+ 1)
    n <- STM.readTVarIO polls
    when (n == 1) $ void $ Async.async do
      change <- STM.atomically $ STM.readTMVar changeVar
      sleep (milliseconds 100)
      report change
    waitForNextPoll (seconds 30)
  STM.readTVarIO polls
