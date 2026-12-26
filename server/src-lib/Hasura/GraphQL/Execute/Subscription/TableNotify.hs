-- Added by the BigBlueButton project (https://github.com/bigbluebutton/hasura-graphql-engine): polls subscriptions when a table they read changes. See BBB-CHANGES.md.

-- | Polls of subscriptions driven by table change notifications.
--
-- Every subscription poller runs its query, sleeps for the refetch interval, and
-- repeats. With this module the sleep also ends when one of the tables the query
-- reads is reported as changed, and a much longer backup interval replaces the
-- refetch interval while every change of the result is known to be reported: the
-- listener is connected, all the tables have the trigger and the query does not
-- depend on the current time. Otherwise the poller keeps its refetch interval.
module Hasura.GraphQL.Execute.Subscription.TableNotify
  ( TableNotify,
    newTableNotify,
    TableChange (..),
    QueryReads (..),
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

data QueryReads = QueryReads
  { -- | the tables (@schema.name@) the query reads
    qrTables :: HashSet Text,
    -- | whether the result changes only when one of the tables is reported as changed
    qrAllChangesReported :: Bool
  }

-- | What a backend provides to support this for one query.
data TableChangeSource = TableChangeSource
  { tcsReads :: IO (Either QErr QueryReads),
    -- | report the changes of the source's tables; returns only when it fails
    tcsListen :: (TableChange -> IO ()) -> IO (Either QErr ())
  }

data WaitingPoller = WaitingPoller
  { wpSource :: SourceName,
    -- | Nothing until found, and again after the listener reconnects, as the database may be another
    wpReads :: STM.TVar (Maybe QueryReads),
    -- | set when a table changed since the last poll started
    wpChanged :: STM.TVar Bool
  }

data TableNotify = TableNotify
  { -- | the least time between two polls of a poller
    tnMinInterval :: DiffTime,
    -- | the interval of the pollers whose changes are all reported
    tnBackupInterval :: DiffTime,
    tnPollers :: STM.TVar (HashMap UUID WaitingPoller),
    -- | the sources that have a listener, and whether it is connected
    tnListeners :: STM.TVar (HashMap SourceName Bool)
  }

newTableNotify :: DiffTime -> DiffTime -> IO TableNotify
newTableNotify minInterval backupInterval =
  TableNotify minInterval backupInterval <$> STM.newTVarIO mempty <*> STM.newTVarIO mempty

-- | Runs a poller, giving it the action that waits for the next poll, which takes the
-- refetch interval.
withTableNotify ::
  L.Logger L.Hasura ->
  Maybe TableNotify ->
  SourceName ->
  -- | the poller's id
  UUID ->
  Maybe TableChangeSource ->
  -- | whether there is a reason to poll again other than a change, like a new subscriber
  STM.STM Bool ->
  ((DiffTime -> IO ()) -> IO a) ->
  IO a
withTableNotify logger (Just notify) source pollerId (Just changeSource) isPollPending runPoller = do
  ensureListener logger notify source changeSource
  poller <- WaitingPoller source <$> STM.newTVarIO Nothing <*> STM.newTVarIO False
  let modifyPollers = STM.atomically . STM.modifyTVar' (tnPollers notify)
  bracket_
    (modifyPollers $ HashMap.insert pollerId poller)
    (modifyPollers $ HashMap.delete pollerId)
    (runPoller $ waitForNextPoll logger notify changeSource poller isPollPending)
withTableNotify _ _ _ _ _ _ runPoller = runPoller sleep

-- | Waits for the interval, or less if there is a reason to poll. The changed flag is cleared
-- before the poll starts, so a change during the poll causes another one.
waitForNextPoll :: L.Logger L.Hasura -> TableNotify -> TableChangeSource -> WaitingPoller -> STM.STM Bool -> DiffTime -> IO ()
waitForNextPoll logger notify changeSource poller isPollPending refetchInterval = do
  connected <- STM.atomically isConnected
  when connected $ findReads logger changeSource poller
  allChangesReported <- maybe False qrAllChangesReported <$> STM.readTVarIO (wpReads poller)
  let interval = if connected && allChangesReported then tnBackupInterval notify else refetchInterval
      minWait = min (tnMinInterval notify) interval
  sleep minWait
  timedOut <- STM.registerDelay $ fromInteger $ diffTimeToPicoseconds (interval - minWait) `div` 1000000
  STM.atomically $ do
    ready <- or <$> sequence [STM.readTVar (wpChanged poller), STM.readTVar timedOut, isPollPending]
    STM.check ready
    STM.writeTVar (wpChanged poller) False
  where
    isConnected = HashMap.lookupDefault False (wpSource poller) <$> STM.readTVar (tnListeners notify)

-- | Finds what the query reads, if not known. This happens after the poller's first poll, not to
-- delay it, and asks for another one, as changes until now were not noticed.
findReads :: L.Logger L.Hasura -> TableChangeSource -> WaitingPoller -> IO ()
findReads logger changeSource poller = do
  known <- isJust <$> STM.readTVarIO (wpReads poller)
  unless known $ do
    reads' <-
      tcsReads changeSource >>= \case
        Right queryReads -> pure queryReads
        Left err -> do
          logError logger ("cannot find the tables of a subscription, it will only poll by interval: " <> showQErr err)
          pure $ QueryReads mempty False
    STM.atomically $ do
      STM.writeTVar (wpReads poller) $ Just reads'
      STM.writeTVar (wpChanged poller) True

-- | One listener per source, started with the source's first poller.
ensureListener :: L.Logger L.Hasura -> TableNotify -> SourceName -> TableChangeSource -> IO ()
ensureListener logger notify source changeSource = mask_ $ do
  isNew <- STM.atomically $ do
    listeners <- STM.readTVar (tnListeners notify)
    let isNew = not $ HashMap.member source listeners
    when isNew $ STM.writeTVar (tnListeners notify) $ HashMap.insert source False listeners
    pure isNew
  when isNew
    $ void
    $ forkImmortal ("tableNotifyListener." <> T.unpack (toTxt source)) logger
    $ forever
    $ do
      result <- tcsListen changeSource (STM.atomically . onChange)
      STM.atomically $ do
        setConnected False
        -- to go back to their refetch interval
        forPollers $ \poller -> STM.writeTVar (wpChanged poller) True
      for_ (either Just (const Nothing) result) $ \err ->
        logError logger ("lost the table change listener of source " <> source <<> ", reconnecting: " <> showQErr err)
      sleep (seconds 1)
  where
    setConnected = STM.modifyTVar' (tnListeners notify) . HashMap.insert source

    forPollers action = do
      pollers <- STM.readTVar (tnPollers notify)
      for_ pollers $ \poller -> when (wpSource poller == source) $ action poller

    onChange = \case
      AnyTableChanged -> do
        setConnected True
        forPollers $ \poller -> do
          STM.writeTVar (wpReads poller) Nothing
          STM.writeTVar (wpChanged poller) True
      TableChanged table -> forPollers $ \poller -> do
        isRead <- maybe False (HashSet.member table . qrTables) <$> STM.readTVar (wpReads poller)
        when isRead $ STM.writeTVar (wpChanged poller) True

logError :: L.Logger L.Hasura -> Text -> IO ()
logError logger = L.unLogger logger . L.UnstructuredLog L.LevelError . fromString . T.unpack
