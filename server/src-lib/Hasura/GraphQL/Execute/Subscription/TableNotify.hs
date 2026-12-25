-- Added by the BigBlueButton project (https://github.com/bigbluebutton/hasura-graphql-engine): wakes live query pollers when a table they read changes. See BBB-CHANGES.md.

-- | Early polls for live queries, driven by table change notifications.
--
-- Every live query poller runs its query, sleeps for the refetch interval, and
-- repeats. With this module the sleep also ends when one of the tables the query
-- reads is reported as changed. The interval stays as the upper bound, so a lost
-- notification costs at most what the poller always cost: one interval.
module Hasura.GraphQL.Execute.Subscription.TableNotify
  ( TableNotify,
    newTableNotify,
    TableChange (..),
    TableChangeSource (..),
    withTableNotify,
  )
where

import Control.Concurrent.Extended (forkImmortal, sleep)
import Control.Concurrent.STM qualified as STM
import Control.Exception (bracket_, mask_)
import Data.HashMap.Strict qualified as HashMap
import Data.HashSet qualified as HashSet
import Data.String (fromString)
import Data.Text qualified as T
import Data.Text.Extended
import Data.Time.Clock (diffTimeToPicoseconds)
import Data.UUID (UUID)
import Hasura.Base.Error
import Hasura.Logging qualified as L
import Hasura.Prelude
import Hasura.RQL.Types.Common (SourceName)

data TableChange
  = -- | the table (@schema.name@) changed
    TableChanged Text
  | -- | the listener has just (re)connected: changes may have been missed
    AnyTableChanged

-- | What a backend provides to support early polls of one query.
data TableChangeSource = TableChangeSource
  { -- | the tables (@schema.name@) the query reads
    tcsTables :: IO (Either QErr (HashSet Text)),
    -- | report the changes of the source's tables; returns only when it fails
    tcsListen :: (TableChange -> IO ()) -> IO (Either QErr ())
  }

data WaitingPoller = WaitingPoller
  { wpSource :: SourceName,
    wpTables :: HashSet Text,
    -- | set when a table changed since the last poll started
    wpChanged :: STM.TVar Bool
  }

data TableNotify = TableNotify
  { -- | the least time between two polls of a poller
    tnMinInterval :: DiffTime,
    tnPollers :: STM.TVar (HashMap UUID WaitingPoller),
    -- | the sources that already have a listener
    tnListening :: STM.TVar (HashSet SourceName)
  }

newTableNotify :: DiffTime -> IO TableNotify
newTableNotify minInterval =
  TableNotify minInterval <$> STM.newTVarIO mempty <*> STM.newTVarIO mempty

-- | Runs a poller, giving it the action that waits for the next poll.
withTableNotify ::
  L.Logger L.Hasura ->
  Maybe TableNotify ->
  SourceName ->
  -- | the poller's id
  UUID ->
  Maybe TableChangeSource ->
  -- | whether there are subscribers still without a result, which are not made to wait
  STM.STM Bool ->
  ((DiffTime -> IO ()) -> IO a) ->
  IO a
withTableNotify logger (Just notify) source pollerId (Just changeSource) hasNewSubscribers runPoller = do
  ensureListener logger notify source changeSource
  tables <-
    tcsTables changeSource >>= \case
      Right tables -> pure tables
      Left err -> do
        logError logger ("cannot find the tables of a live query, it will only poll by interval: " <> showQErr err)
        pure mempty
  changed <- STM.newTVarIO False
  let modifyPollers = STM.atomically . STM.modifyTVar' (tnPollers notify)
  bracket_
    (modifyPollers $ HashMap.insert pollerId $ WaitingPoller source tables changed)
    (modifyPollers $ HashMap.delete pollerId)
    (runPoller $ waitForChange (tnMinInterval notify) changed hasNewSubscribers)
withTableNotify _ _ _ _ _ _ runPoller = runPoller sleep

-- | Waits for the interval, or less if a table changes or a subscriber arrives. The flag is cleared before
-- the poll starts, so a change during the poll causes another one.
waitForChange :: DiffTime -> STM.TVar Bool -> STM.STM Bool -> DiffTime -> IO ()
waitForChange minInterval changed hasNewSubscribers interval = do
  let minWait = min minInterval interval
  sleep minWait
  timedOut <- STM.registerDelay $ fromInteger $ diffTimeToPicoseconds (interval - minWait) `div` 1000000
  STM.atomically $ do
    ready <- or <$> sequence [STM.readTVar changed, STM.readTVar timedOut, hasNewSubscribers]
    STM.check ready
    STM.writeTVar changed False

-- | One listener per source, started with the source's first poller.
ensureListener :: L.Logger L.Hasura -> TableNotify -> SourceName -> TableChangeSource -> IO ()
ensureListener logger notify source changeSource = mask_ $ do
  isNew <- STM.atomically $ do
    listening <- STM.readTVar (tnListening notify)
    STM.writeTVar (tnListening notify) $ HashSet.insert source listening
    pure $ not $ HashSet.member source listening
  when isNew
    $ void
    $ forkImmortal ("tableNotifyListener." <> T.unpack (toTxt source)) logger
    $ forever
    $ do
      result <- tcsListen changeSource (wakePollers notify source)
      for_ (either Just (const Nothing) result) $ \err ->
        logError logger ("lost the table change listener of source " <> source <<> ", reconnecting: " <> showQErr err)
      sleep (seconds 1)

wakePollers :: TableNotify -> SourceName -> TableChange -> IO ()
wakePollers notify source change = STM.atomically $ do
  pollers <- STM.readTVar (tnPollers notify)
  for_ pollers $ \poller ->
    when (wpSource poller == source && isAffected poller) $ STM.writeTVar (wpChanged poller) True
  where
    isAffected poller = case change of
      TableChanged table -> table `HashSet.member` wpTables poller
      AnyTableChanged -> True

logError :: L.Logger L.Hasura -> Text -> IO ()
logError logger = L.unLogger logger . L.UnstructuredLog L.LevelError . fromString . T.unpack
