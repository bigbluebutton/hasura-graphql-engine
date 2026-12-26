-- Added by the BigBlueButton project (https://github.com/bigbluebutton/hasura-graphql-engine): polls subscriptions when a table they read changes. See BBB-CHANGES.md.

-- | Polls of subscriptions driven by table change notifications.
--
-- Every subscription poller runs its query, sleeps for the refetch interval, and
-- repeats. With this module the sleep also ends when one of the tables the query
-- reads is reported as changed, and a much longer backup interval replaces the
-- refetch interval while every change of the result is known to be reported: the
-- listener is connected, all the tables have the trigger and time alone does not
-- bring new results. Otherwise the poller keeps its refetch interval.
--
-- A change may say which subscribers it is for, by their session variables (for
-- instance the meeting). Then only their cohorts are polled.
--
-- Changes never cause more work than the refetch interval would: see 'Budget'.
module Hasura.GraphQL.Execute.Subscription.TableNotify
  ( TableNotify,
    newTableNotify,
    TableChange (..),
    QueryReads (..),
    TableChangeSource (..),
    PollerCohorts (..),
    IsCohortDue,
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
import GHC.Clock (getMonotonicTime)
import Hasura.Authentication.Session (SessionVariables, getSessionVariableValue, getSessionVariablesSet)
import Hasura.Base.Error
import Hasura.Logging qualified as L
import Hasura.Prelude
import Hasura.RQL.Types.Common (SourceName)

data TableChange
  = -- | the table (@schema.name@) changed, for the subscribers with these session variables
    TableChanged Text SessionVariables
  | -- | the listener has just (re)connected: changes may have been missed
    AnyTableChanged

data QueryReads = QueryReads
  { -- | the tables (@schema.name@) the query reads
    qrTables :: HashSet Text,
    -- | whether there is something new to send only when one of the tables is reported as changed
    qrAllChangesReported :: Bool
  }

-- | What a backend provides to support this for one query.
data TableChangeSource = TableChangeSource
  { tcsReads :: IO (Either QErr QueryReads),
    -- | report the changes of the source's tables; returns only when it fails
    tcsListen :: (TableChange -> IO ()) -> IO (Either QErr ())
  }

-- | What a poller tells about its cohorts.
data PollerCohorts = PollerCohorts
  { -- | the session variables of each cohort, only with those the query uses
    pcSessionVariables :: STM.STM [SessionVariables],
    -- | whether some cohort has to be polled for a reason other than a change, like a new
    -- subscriber. The poller itself adds these cohorts to the poll.
    pcIsAnyPending :: STM.STM Bool,
    -- | whether the last poll failed, so that what it was for is still to be sent
    pcLastPollFailed :: STM.STM Bool
  }

-- | Whether the cohort with these session variables has to be polled.
type IsCohortDue = SessionVariables -> Bool

-- | The changes since the last poll started.
data Changes
  = -- | for the subscribers with any of these session variables
    ChangesFor (HashSet SessionVariables)
  | ChangesForAll

instance Semigroup Changes where
  ChangesFor a <> ChangesFor b = ChangesFor (a <> b)
  _ <> _ = ChangesForAll

instance Monoid Changes where
  mempty = ChangesFor mempty

changesFor :: SessionVariables -> Changes
changesFor variables
  | variables == mempty = ChangesForAll
  | otherwise = ChangesFor $ HashSet.singleton variables

-- | A query that does not use a session variable of the change may read its rows anyway.
isDue :: Changes -> IsCohortDue
isDue ChangesForAll _ = True
isDue (ChangesFor changes) cohort = any (\change -> all (matches change) $ getSessionVariablesSet change) changes
  where
    matches change variable = maybe True ((== getSessionVariableValue variable change) . Just) $ getSessionVariableValue variable cohort

data WaitingPoller = WaitingPoller
  { wpSource :: SourceName,
    -- | Nothing until found, and again after the listener reconnects, as the database may be another
    wpReads :: STM.TVar (Maybe QueryReads),
    -- | the changes since the last poll started
    wpChanges :: STM.TVar Changes,
    wpBudget :: STM.TVar Budget
  }

-- | Keeps the work caused by changes within what the refetch interval would cause.
--
-- A poll of all the cohorts costs 1, a poll of some of them costs their share, and each refetch
-- interval gives 1, up to 'maxCredit'. So after a calm period the changes are sent at once, and
-- when they do not stop, like when many users join, the poller slows down to the refetch interval.
data Budget = Budget
  { bCredit :: Double,
    -- | when the credit was updated, in seconds
    bUpdatedAt :: Double,
    -- | when the last poll of all the cohorts ended, in seconds; Nothing during one
    bAllPolledAt :: Maybe Double
  }

maxCredit :: Double
maxCredit = 5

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

-- | Runs a poller for ever, given the action that polls the due cohorts and returns the refetch
-- interval.
withTableNotify ::
  L.Logger L.Hasura ->
  Maybe TableNotify ->
  SourceName ->
  -- | the poller's id
  UUID ->
  Maybe TableChangeSource ->
  PollerCohorts ->
  (IsCohortDue -> IO DiffTime) ->
  IO a
withTableNotify logger (Just notify) source pollerId (Just changeSource) cohorts poll = do
  ensureListener logger notify source changeSource
  now <- getMonotonicTime
  poller <- WaitingPoller source <$> STM.newTVarIO Nothing <*> STM.newTVarIO mempty <*> STM.newTVarIO (Budget maxCredit now Nothing)
  let modifyPollers = STM.atomically . STM.modifyTVar' (tnPollers notify)
      loop isCohortDue = poll isCohortDue >>= waitForNextPoll logger notify changeSource poller cohorts >>= loop
  bracket_
    (modifyPollers $ HashMap.insert pollerId poller)
    (modifyPollers $ HashMap.delete pollerId)
    (loop $ const True)
withTableNotify _ _ _ _ _ _ poll = forever $ poll (const True) >>= sleep

-- | Waits for the interval, or less if there is a reason to poll, and tells which cohorts are due.
-- The changes are cleared before the poll starts, so one during the poll causes another poll.
waitForNextPoll :: L.Logger L.Hasura -> TableNotify -> TableChangeSource -> WaitingPoller -> PollerCohorts -> DiffTime -> IO IsCohortDue
waitForNextPoll logger notify changeSource poller cohorts refetchInterval = do
  connected <- STM.atomically isConnected
  when connected $ findReads logger changeSource poller
  allChangesReported <- maybe False qrAllChangesReported <$> STM.readTVarIO (wpReads poller)
  lastPollFailed <- STM.atomically $ pcLastPollFailed cohorts
  let interval = if connected && allChangesReported && not lastPollFailed then tnBackupInterval notify else refetchInterval
      minWait = min (tnMinInterval notify) interval
  now <- getMonotonicTime
  budget <- STM.atomically $ do
    STM.modifyTVar' (wpBudget poller) $ \budget -> (refill now budget) {bAllPolledAt = Just $ fromMaybe now $ bAllPolledAt budget}
    STM.readTVar $ wpBudget poller
  -- the interval counts from the end of the last poll of all the cohorts, but not less than the minimum
  allDue <- timer $ max minWait $ interval - realToFrac (now - fromMaybe now (bAllPolledAt budget))
  hasBudget <- timer $ max minWait $ realToFrac (negate $ bCredit budget) * refetchInterval
  sleep minWait
  (changes, sessions) <- STM.atomically $ do
    timedOut <- STM.readTVar allDue
    canPollChanges <- STM.readTVar hasBudget
    changes <- STM.readTVar $ wpChanges poller
    sessions <- pcSessionVariables cohorts
    isAnyPending <- pcIsAnyPending cohorts
    let due
          | timedOut = Just ChangesForAll
          | canPollChanges && any (isDue changes) sessions = Just changes
          | isAnyPending = Just mempty
          | otherwise = Nothing
    case due of
      Nothing -> do
        -- nobody is subscribed to what changed
        when (canPollChanges && hasChanges changes) $ STM.writeTVar (wpChanges poller) mempty
        STM.retry
      Just polled -> do
        when (timedOut || canPollChanges) $ STM.writeTVar (wpChanges poller) mempty
        pure (polled, sessions)
  polledAt <- getMonotonicTime
  let share = case changes of
        ChangesForAll -> 1
        _ -> fromIntegral (length $ filter (isDue changes) sessions) / fromIntegral (max 1 $ length sessions)
      spend budget' =
        budget'
          { bCredit = bCredit budget' - share,
            bAllPolledAt = if isForAll changes then Nothing else bAllPolledAt budget'
          }
  STM.atomically $ STM.modifyTVar' (wpBudget poller) $ spend . refill polledAt
  pure $ isDue changes
  where
    isConnected = HashMap.lookupDefault False (wpSource poller) <$> STM.readTVar (tnListeners notify)

    timer = STM.registerDelay . fromInteger . (`div` 1000000) . diffTimeToPicoseconds

    refill now budget =
      budget
        { bCredit = min maxCredit $ bCredit budget + (now - bUpdatedAt budget) / max 0.001 (realToFrac refetchInterval),
          bUpdatedAt = now
        }

    isForAll = \case
      ChangesForAll -> True
      ChangesFor _ -> False

    hasChanges = \case
      ChangesForAll -> True
      ChangesFor changes -> not $ HashSet.null changes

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
      STM.writeTVar (wpChanges poller) ChangesForAll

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
        forPollers $ \poller -> STM.writeTVar (wpChanges poller) ChangesForAll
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
          STM.writeTVar (wpChanges poller) ChangesForAll
      TableChanged table variables -> forPollers $ \poller -> do
        isRead <- maybe False (HashSet.member table . qrTables) <$> STM.readTVar (wpReads poller)
        when isRead $ STM.modifyTVar' (wpChanges poller) (<> changesFor variables)

logError :: L.Logger L.Hasura -> Text -> IO ()
logError logger = L.unLogger logger . L.UnstructuredLog L.LevelError . fromString . T.unpack
