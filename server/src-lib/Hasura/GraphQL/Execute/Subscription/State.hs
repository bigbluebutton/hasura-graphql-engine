-- Modified by the BigBlueButton project (https://github.com/bigbluebutton/hasura-graphql-engine):
-- removeStreamingQuery decrements the poller's operation name count and the active
-- subscriptions gauge once per removed subscriber instead of once per cohort; the active
-- subscriptions gauge is labeled by operation name, always, without the query hash; it keeps
-- the gauge of the pollers serving each operation, and a removed poller takes its share of the
-- per-operation cohorts gauge out. See BBB-CHANGES.md.
{-# LANGUAGE TemplateHaskell #-}

-- | Top-level management of subscription poller threads.
-- The implementation of the polling itself is
-- in "Hasura.GraphQL.Execute.Subscription.Poll". See "Hasura.GraphQL.Execute.Subscription" for high-level
-- details.
module Hasura.GraphQL.Execute.Subscription.State
  ( SubscriptionsState (..),
    initSubscriptionsState,
    dumpSubscriptionsState,
    SubscriberDetails,
    SubscriptionPostPollHook,
    addLiveQuery,
    addStreamSubscriptionQuery,
    removeLiveQuery,
    removeStreamingQuery,
    LiveAsyncActionQueryOnSource (..),
    LiveAsyncActionQueryWithNoRelationships (..),
    LiveAsyncActionQuery (..),
    AsyncActionQueryLive (..),
    AsyncActionSubscriptionState,
    addAsyncActionLiveQuery,
    removeAsyncActionLiveQuery,
  )
where

import Control.Concurrent.Extended (forkImmortal)
import Control.Concurrent.STM qualified as STM
import Control.Exception (mask_)
import Control.Immortal qualified as Immortal
import Control.Lens (view)
import Data.Aeson.Extended qualified as J
import Data.Aeson.Ordered qualified as JO
import Data.HashMap.Strict qualified as HashMap
import Data.HashSet qualified as Set
import Data.IORef (newIORef)
import Data.Monoid (Endo)
import Data.String
import Data.Text.Extended
import Data.UUID.V4 qualified as UUID
import GHC.AssertNF.CPP
import Hasura.Base.Error
import Hasura.GraphQL.Execute.Backend
import Hasura.GraphQL.Execute.Subscription.Options
import Hasura.GraphQL.Execute.Subscription.Plan
import Hasura.GraphQL.Execute.Subscription.Poll
import Hasura.GraphQL.Execute.Subscription.Poll.Common (PollerResponseState (PRSError, PRSSuccess))
import Hasura.GraphQL.Execute.Subscription.TMap qualified as TMap
import Hasura.GraphQL.Execute.Subscription.TableNotify
import Hasura.GraphQL.ParameterizedQueryHash (ParameterizedQueryHash)
import Hasura.GraphQL.Transport.Backend
import Hasura.GraphQL.Transport.HTTP.Protocol (OperationName)
import Hasura.GraphQL.Transport.WebSocket.Protocol (OperationId)
import Hasura.Logging qualified as L
import Hasura.Prelude
import Hasura.RQL.IR.ModelInformation
import Hasura.RQL.Types.Action
import Hasura.RQL.Types.Common (SourceName)
import Hasura.RQL.Types.Subscription (SubscriptionType (..))
import Hasura.SQL.AnyBackend qualified as AB
import Hasura.Server.Metrics (ServerMetrics (..))
import Hasura.Server.Prometheus
  ( PrometheusMetrics (..),
    SubscriptionKindLabel,
    SubscriptionLabel,
    SubscriptionMetrics (..),
    forgetPollerByOperation,
    liveQuerySubscriptionLabel,
    observePollStart,
    registerPollerByOperation,
    streamingSubscriptionLabel,
    subscriptionLabel,
  )
import Hasura.Server.Types (GranularPrometheusMetricsState (..), ModelInfoLogState, RequestId)
import Language.GraphQL.Draft.Syntax qualified as G
import Refined (unrefine)
import StmContainers.Map qualified as STMMap
import System.Metrics.Gauge qualified as EKG.Gauge
import System.Metrics.Prometheus.Gauge qualified as Prometheus.Gauge
import System.Metrics.Prometheus.GaugeVector qualified as GaugeVector

-- | The top-level datatype that holds the state for all active subscriptions.
--
-- NOTE!: This must be kept consistent with a websocket connection's
-- 'OperationMap', in 'onClose' and 'onStart'.
data SubscriptionsState = SubscriptionsState
  { _ssLiveQueryMap :: PollerMap (),
    _ssStreamQueryMap :: PollerMap (STM.TVar CursorVariableValues),
    -- | A hook function which is run after each fetch cycle
    _ssPostPollHook :: SubscriptionPostPollHook,
    _ssAsyncActions :: AsyncActionSubscriptionState,
    -- | Polls on table changes, when enabled
    _ssTableNotify :: Maybe TableNotify
  }

initSubscriptionsState :: Maybe TableNotify -> SubscriptionPostPollHook -> IO SubscriptionsState
initSubscriptionsState tableNotify pollHook =
  STM.atomically
    $ SubscriptionsState
    <$> STMMap.new
    <*> STMMap.new
    <*> pure pollHook
    <*> TMap.new
    <*> pure tableNotify

-- | For dev debugging, output subject to change.
dumpSubscriptionsState :: Bool -> LiveQueriesOptions -> StreamQueriesOptions -> SubscriptionsState -> IO J.Value
dumpSubscriptionsState extended liveQOpts streamQOpts (SubscriptionsState lqMap streamMap _ _ _) = do
  lqMapJ <- dumpPollerMap extended lqMap
  streamMapJ <- dumpPollerMap extended streamMap
  return
    $ J.object
      [ "options" J..= liveQOpts,
        "live_queries_map" J..= lqMapJ,
        "stream_queries_map" J..= streamMapJ,
        "stream_queries_options" J..= streamQOpts
      ]

-- | SubscriberDetails contains the data required to locate a subscriber
--   in the correct cohort within the correct poller in the operation map.
data SubscriberDetails = SubscriberDetails
  { _sdPoller :: BackendPollerKey,
    _sdCohort :: CohortKey, -- We only keep this for live queries - we don't rely on it for streaming subscriptions
    _sdSubscriber :: SubscriberId
  }
  deriving (Show)

-- | `findPollerForSubscriber` places a subscriber in the correct poller.
--   If the poller doesn't exist then we create one otherwise we return the
--   existing one.
findPollerForSubscriber ::
  Subscriber ->
  PollerMap streamCursorVars ->
  BackendPollerKey ->
  CohortKey ->
  (Subscriber -> Cohort streamCursorVars -> STM.STM streamCursorVars) ->
  (Subscriber -> Poller streamCursorVars -> STM.STM streamCursorVars) ->
  PollerId ->
  ParameterizedQueryHash ->
  Maybe OperationName ->
  -- | the poller, when it is newly created, and whether the operation is new to the poller
  STM.STM (Maybe (Poller streamCursorVars), Bool)
findPollerForSubscriber subscriber pollerMap pollerKey cohortKey addToCohort addToPoller pollerId parameterizedQueryHash maybeOperationName =
  -- a handler is returned only when it is newly created
  STMMap.lookup pollerKey pollerMap >>= \case
    Just poller -> do
      -- Found a poller, now check if a cohort also exists
      _ <-
        TMap.lookup cohortKey (_pCohorts poller) >>= \case
          -- cohort found too! Simply add the subscriber to the cohort
          Just cohort -> addToCohort subscriber cohort
          -- cohort not found. Create a cohort with the subscriber and add
          -- the cohort to the poller
          Nothing -> addToPoller subscriber poller
      operationEntered <- enterOperationName maybeOperationName (_pOperationNamesMap poller)
      return (Nothing, operationEntered)
    Nothing -> do
      -- no poller found, so create one with the cohort
      -- and the subscriber within it.
      operationNamesMap <- TMap.new
      TMap.insert 1 maybeOperationName operationNamesMap
      !poller <- Poller <$> TMap.new <*> STM.newTVar PRSSuccess <*> STM.newEmptyTMVar <*> pure pollerId <*> pure parameterizedQueryHash <*> pure operationNamesMap
      _ <- addToPoller subscriber poller
      STMMap.insert poller pollerKey pollerMap
      return (Just poller, True)

-- | Adds the operation name of the subscription to the poller, if it doesn't exist, else
-- increments the count for the operation name. True when the poller did not serve the
-- operation before.
enterOperationName :: Maybe OperationName -> TMap.TMap (Maybe OperationName) Int -> STM.STM Bool
enterOperationName maybeOperationName operationNamesMap =
  TMap.lookup maybeOperationName operationNamesMap >>= \case
    Nothing -> TMap.insert 1 maybeOperationName operationNamesMap $> True
    Just _ -> TMap.adjust (+ 1) maybeOperationName operationNamesMap $> False

-- | Counts down a subscriber of the operation in the poller. True when it was the operation's
-- last subscriber in the poller.
leaveOperationName :: Maybe OperationName -> TMap.TMap (Maybe OperationName) Int -> STM.STM Bool
leaveOperationName maybeOperationName operationNamesMap =
  TMap.lookup maybeOperationName operationNamesMap >>= \case
    -- If only one operation name is present in the map, delete it
    Just 1 -> TMap.delete maybeOperationName operationNamesMap $> True
    -- If the count of a operation name is more than 1, then it means there
    -- are more subscriptions with the same name and we should keep emitting
    -- the metrics until the all the subscription with that operaion name are
    -- removed
    Just _ -> TMap.adjust (\v -> v - 1) maybeOperationName operationNamesMap $> False
    Nothing -> pure False

pollerCohorts :: Poller streamCursorVars -> PollerCohorts
pollerCohorts poller =
  PollerCohorts
    { pcSessionVariables = map (view cvSessionVariables) . HashMap.keys <$> TMap.getMap (_pCohorts poller),
      -- the new subscribers have not been sent a result yet
      pcIsAnyPending = do
        cohorts <- TMap.getMap (_pCohorts poller)
        not . and <$> traverse (TMap.null . _cNewSubscribers) cohorts,
      pcLastPollFailed = (== PRSError) <$> STM.readTVar (_pPollerState poller)
    }

-- | Counts a poller in or out of the pollers serving an operation.
countPollerOfOperation :: PrometheusMetrics -> SubscriptionKindLabel -> Maybe OperationName -> (GaugeVector.GaugeVector SubscriptionLabel -> SubscriptionLabel -> IO ()) -> IO ()
countPollerOfOperation prometheusMetrics kind maybeOperationName change =
  subscriptionLabel prometheusMetrics kind maybeOperationName
    >>= change (submActivePollersByOperation $ pmSubscriptionMetrics prometheusMetrics)

-- | Fork a thread handling a regular (live query) subscription
addLiveQuery ::
  forall b.
  (BackendTransport b) =>
  L.Logger L.Hasura ->
  ServerMetrics ->
  PrometheusMetrics ->
  SubscriberMetadata ->
  SubscriptionsState ->
  IO (LiveQueriesOptions, StreamQueriesOptions) ->
  SourceName ->
  ParameterizedQueryHash ->
  -- | operation name of the query
  Maybe OperationName ->
  RequestId ->
  SubscriptionQueryPlan b (MultiplexedQuery b) ->
  IO GranularPrometheusMetricsState ->
  -- | the action to be executed when result changes
  OnChange ->
  (Maybe (Endo JO.Value)) ->
  [ModelInfoPart] ->
  IO ModelInfoLogState ->
  IO SubscriberDetails
addLiveQuery
  logger
  serverMetrics
  prometheusMetrics
  subscriberMetadata
  subscriptionState
  getSubscriptionOptions
  source
  parameterizedQueryHash
  operationName
  requestId
  plan
  granularPrometheusMetricsState
  onResultAction
  modifier
  modelInfo
  modelInfoLogStatus = do
    -- CAREFUL!: It's absolutely crucial that we can't throw any exceptions here!

    -- disposable subscriber UUID:
    subscriberId <- newSubscriberId
    let !subscriber = Subscriber subscriberId subscriberMetadata requestId operationName onResultAction

    $assertNFHere subscriber -- so we don't write thunks to mutable vars
    pollerId <- PollerId <$> UUID.nextRandom
    (pollerMaybe, operationEntered) <-
      STM.atomically
        $ findPollerForSubscriber
          subscriber
          lqMap
          handlerId
          cohortKey
          addToCohort
          addToPoller
          pollerId
          parameterizedQueryHash
          operationName

    -- we can then attach a polling thread if it is new the livequery can only be
    -- cancelled after putTMVar
    for_ pollerMaybe $ \poller -> do
      registerPollerByOperation prometheusMetrics (unPollerId pollerId)
      previousPollStart <- newIORef Nothing
      threadRef <- forkImmortal ("pollLiveQuery." <> show pollerId) logger
        $ withTableNotify
          logger
          tableNotify
          source
          (unPollerId pollerId)
          (tableChangeSource @b LiveQuery sourceConfig query resolvedConnectionTemplate)
          (pollerCohorts poller)
        $ \isCohortDue -> do
          observePollStart prometheusMetrics liveQuerySubscriptionLabel previousPollStart
          (lqOpts, _) <- getSubscriptionOptions
          let SubscriptionsOptions _ refetchInterval = lqOpts
          pollLiveQuery @b
            pollerId
            (_pPollerState poller)
            lqOpts
            (source, sourceConfig)
            role
            parameterizedQueryHash
            query
            (_pCohorts poller)
            (isCohortDue . view cvSessionVariables)
            postPollHook
            prometheusMetrics
            granularPrometheusMetricsState
            (_pOperationNamesMap poller)
            resolvedConnectionTemplate
            modifier
            logger
            modelInfo
            modelInfoLogStatus
          pure $ unrefine $ unRefetchInterval refetchInterval
      let !pState = PollerIOState threadRef pollerId
      $assertNFHere pState -- so we don't write thunks to mutable vars
      STM.atomically $ STM.putTMVar (_pIOState poller) pState
      liftIO $ Prometheus.Gauge.inc $ submActiveLiveQueryPollers $ pmSubscriptionMetrics $ prometheusMetrics

    liftIO $ EKG.Gauge.inc $ smActiveSubscriptions serverMetrics
    liftIO
      $ subscriptionLabel prometheusMetrics liveQuerySubscriptionLabel operationName
      >>= GaugeVector.inc (submActiveSubscriptions $ pmSubscriptionMetrics prometheusMetrics)
    when operationEntered $ countPollerOfOperation prometheusMetrics liveQuerySubscriptionLabel operationName GaugeVector.inc
    liftIO $ EKG.Gauge.inc $ smActiveLiveQueries serverMetrics

    pure $ SubscriberDetails handlerId cohortKey subscriberId
    where
      SubscriptionsState lqMap _ postPollHook _ tableNotify = subscriptionState
      SubscriptionQueryPlan (ParameterizedSubscriptionQueryPlan role query) sourceConfig cohortId resolvedConnectionTemplate cohortKey _ = plan

      handlerId = BackendPollerKey $ AB.mkAnyBackend @b $ PollerKey source role (toTxt query) resolvedConnectionTemplate parameterizedQueryHash

      addToCohort subscriber = TMap.insert subscriber (_sId subscriber) . _cNewSubscribers

      addToPoller subscriber handler = do
        !newCohort <-
          Cohort cohortId
            <$> STM.newTVar Nothing
            <*> TMap.new
            <*> TMap.new
            <*> pure ()
        addToCohort subscriber newCohort
        TMap.insert newCohort cohortKey $ _pCohorts handler

-- | Fork a thread handling a streaming subscription
addStreamSubscriptionQuery ::
  forall b.
  (BackendTransport b) =>
  L.Logger L.Hasura ->
  ServerMetrics ->
  PrometheusMetrics ->
  SubscriberMetadata ->
  SubscriptionsState ->
  IO (LiveQueriesOptions, StreamQueriesOptions) ->
  SourceName ->
  ParameterizedQueryHash ->
  -- | operation name of the query
  Maybe OperationName ->
  RequestId ->
  -- | root field name
  G.Name ->
  SubscriptionQueryPlan b (MultiplexedQuery b) ->
  IO GranularPrometheusMetricsState ->
  -- | the action to be executed when result changes
  OnChange ->
  -- | the modifier for adding typename for namespaced queries
  (Maybe (Endo JO.Value)) ->
  [ModelInfoPart] ->
  IO ModelInfoLogState ->
  IO SubscriberDetails
addStreamSubscriptionQuery
  logger
  serverMetrics
  prometheusMetrics
  subscriberMetadata
  subscriptionState
  getSubscriptionOptions
  source
  parameterizedQueryHash
  operationName
  requestId
  rootFieldName
  plan
  granularPrometheusMetricsState
  onResultAction
  modifier
  modelInfo
  modelInfoLogStatus = do
    -- CAREFUL!: It's absolutely crucial that we can't throw any exceptions here!

    -- disposable subscriber UUID:
    subscriberId <- newSubscriberId
    let !subscriber = Subscriber subscriberId subscriberMetadata requestId operationName onResultAction

    $assertNFHere subscriber -- so we don't write thunks to mutable vars
    pollerId <- PollerId <$> UUID.nextRandom
    (handlerM, operationEntered) <-
      STM.atomically
        $ findPollerForSubscriber
          subscriber
          streamQueryMap
          handlerId
          cohortKey
          addToCohort
          addToPoller
          pollerId
          parameterizedQueryHash
          operationName

    -- we can then attach a polling thread if it is new the subscription can only be
    -- cancelled after putTMVar
    for_ handlerM $ \handler -> do
      registerPollerByOperation prometheusMetrics (unPollerId pollerId)
      previousPollStart <- newIORef Nothing
      -- The cohorts that have just received rows. There may be more, already reported as changes.
      advancedCohorts <- STM.newTVarIO mempty
      let getCohortKeys = STM.atomically $ HashMap.keysSet <$> TMap.getMap (_pCohorts handler)
      threadRef <- forkImmortal ("pollStreamingQuery." <> show (unPollerId pollerId)) logger
        $ withTableNotify
          logger
          tableNotify
          source
          (unPollerId pollerId)
          (tableChangeSource @b Streaming sourceConfig query resolvedConnectionTemplate)
          (pollerCohorts handler) {pcIsAnyPending = (||) <$> (not . Set.null <$> STM.readTVar advancedCohorts) <*> pcIsAnyPending (pollerCohorts handler)}
        $ \isCohortDue -> do
          previousCohortKeys <- getCohortKeys
          advanced <- STM.readTVarIO advancedCohorts
          observePollStart prometheusMetrics streamingSubscriptionLabel previousPollStart
          (_, streamQOpts) <- getSubscriptionOptions
          let SubscriptionsOptions _ refetchInterval = streamQOpts
          pollStreamingQuery @b
            pollerId
            (_pPollerState handler)
            streamQOpts
            (source, sourceConfig)
            role
            parameterizedQueryHash
            query
            (_pCohorts handler)
            (\key -> isCohortDue (view cvSessionVariables key) || Set.member key advanced)
            rootFieldName
            postPollHook
            Nothing
            prometheusMetrics
            granularPrometheusMetricsState
            (_pOperationNamesMap handler)
            resolvedConnectionTemplate
            modifier
            logger
            modelInfo
            modelInfoLogStatus
          when (isJust tableNotify) $ do
            -- the cohort keys have the cursors
            cohortKeys <- getCohortKeys
            STM.atomically $ STM.writeTVar advancedCohorts $ cohortKeys `Set.difference` previousCohortKeys
          pure $ unrefine $ unRefetchInterval refetchInterval
      let !pState = PollerIOState threadRef pollerId
      $assertNFHere pState -- so we don't write thunks to mutable vars
      STM.atomically $ STM.putTMVar (_pIOState handler) pState
      liftIO $ Prometheus.Gauge.inc $ submActiveStreamingPollers $ pmSubscriptionMetrics $ prometheusMetrics

    liftIO $ do
      EKG.Gauge.inc $ smActiveSubscriptions serverMetrics
      EKG.Gauge.inc $ smActiveStreamingSubscriptions serverMetrics

    liftIO
      $ subscriptionLabel prometheusMetrics streamingSubscriptionLabel operationName
      >>= GaugeVector.inc (submActiveSubscriptions $ pmSubscriptionMetrics prometheusMetrics)
    when operationEntered $ countPollerOfOperation prometheusMetrics streamingSubscriptionLabel operationName GaugeVector.inc

    pure $ SubscriberDetails handlerId cohortKey subscriberId
    where
      SubscriptionsState _ streamQueryMap postPollHook _ tableNotify = subscriptionState
      SubscriptionQueryPlan (ParameterizedSubscriptionQueryPlan role query) sourceConfig cohortId resolvedConnectionTemplate cohortKey _ = plan

      handlerId = BackendPollerKey $ AB.mkAnyBackend @b $ PollerKey source role (toTxt query) resolvedConnectionTemplate parameterizedQueryHash

      addToCohort subscriber cohort = do
        TMap.insert subscriber (_sId subscriber) $ _cNewSubscribers cohort
        pure $ _cStreamCursorVariables cohort

      addToPoller subscriber handler = do
        latestCursorValues <-
          STM.newTVar (CursorVariableValues (_unValidatedVariables (_cvCursorVariables cohortKey)))
        !newCohort <- Cohort cohortId <$> STM.newTVar Nothing <*> TMap.new <*> TMap.new <*> pure latestCursorValues
        cohortCursorVals <- addToCohort subscriber newCohort
        TMap.insert newCohort cohortKey $ _pCohorts handler
        pure cohortCursorVals

removeLiveQuery ::
  L.Logger L.Hasura ->
  ServerMetrics ->
  PrometheusMetrics ->
  SubscriptionsState ->
  -- the query and the associated operation
  SubscriberDetails ->
  IO GranularPrometheusMetricsState ->
  Maybe OperationName ->
  IO ()
removeLiveQuery logger serverMetrics prometheusMetrics lqState lqId@(SubscriberDetails handlerId cohortId sinkId) _granularPrometheusMetricsState maybeOperationName = mask_ $ do
  subscriberFound <-
    join
      $ STM.atomically
      $ do
        detM <- getQueryDet lqMap
        case detM of
          Nothing -> return (pure False)
          Just (Poller cohorts pollerState ioState pollerId _ operationNamesMap, cohort) -> do
            subscriberInPoller <- isSubscriberOf sinkId cohort
            operationLeft <- if subscriberInPoller then leaveOperationName maybeOperationName operationNamesMap else pure False
            cleanAction <- cleanHandlerC cohorts pollerState ioState pollerId cohort subscriberInPoller
            let countPollerDown = when operationLeft $ countPollerOfOperation prometheusMetrics liveQuerySubscriptionLabel maybeOperationName GaugeVector.dec
            return (cleanAction >> countPollerDown >> pure subscriberInPoller)
  when subscriberFound $ liftIO $ do
    EKG.Gauge.dec $ smActiveSubscriptions serverMetrics
    EKG.Gauge.dec $ smActiveLiveQueries serverMetrics
  where
    lqMap = _ssLiveQueryMap lqState

    isSubscriberOf subscriberId cohort =
      (||) <$> (isJust <$> TMap.lookup subscriberId (_cExistingSubscribers cohort)) <*> (isJust <$> TMap.lookup subscriberId (_cNewSubscribers cohort))

    getQueryDet subMap = do
      pollerM <- STMMap.lookup handlerId subMap
      fmap join
        $ forM pollerM
        $ \poller -> do
          cohortM <- TMap.lookup cohortId (_pCohorts poller)
          return $ (poller,) <$> cohortM

    cleanHandlerC cohortMap pollerState ioState pollerId cohort subscriberInPoller = do
      let curOps = _cExistingSubscribers cohort
          newOps = _cNewSubscribers cohort
      TMap.delete sinkId curOps
      TMap.delete sinkId newOps
      cohortIsEmpty <-
        (&&)
          <$> TMap.null curOps
          <*> TMap.null newOps
      when cohortIsEmpty $ TMap.delete cohortId cohortMap
      handlerIsEmpty <- TMap.null cohortMap
      let countActiveDown =
            when subscriberInPoller
              $ subscriptionLabel prometheusMetrics liveQuerySubscriptionLabel maybeOperationName
              >>= GaugeVector.dec (submActiveSubscriptions $ pmSubscriptionMetrics prometheusMetrics)
      -- when there is no need for handler i.e, this happens to be the last
      -- operation, take the ref for the polling thread to cancel it
      if handlerIsEmpty
        then do
          STMMap.delete handlerId lqMap
          ioStateM <- STM.tryReadTMVar ioState
          return
            $
            -- deferred IO:
            case ioStateM of
              Just (PollerIOState threadRef installedPollerId) -> do
                Immortal.stop threadRef
                -- A poll of it that is still ending reports nothing to the per-operation gauges
                -- once the poller is forgotten.
                forgetPollerByOperation prometheusMetrics (unPollerId installedPollerId)
                liftIO $ do
                  pollerLastState <- STM.readTVarIO pollerState
                  when (pollerLastState == PRSError)
                    $ Prometheus.Gauge.dec
                    $ submActiveLiveQueryPollersInError
                    $ pmSubscriptionMetrics prometheusMetrics
                  Prometheus.Gauge.dec $ submActiveLiveQueryPollers $ pmSubscriptionMetrics prometheusMetrics
                  countActiveDown
              -- This would seem to imply addLiveQuery broke or a bug
              -- elsewhere. Be paranoid and log:
              Nothing -> do
                forgetPollerByOperation prometheusMetrics (unPollerId pollerId)
                L.unLogger logger
                  $ L.UnstructuredLog L.LevelError
                  $ fromString
                  $ "In removeLiveQuery no worker thread installed. Please report this as a bug: "
                  <> show lqId
                countActiveDown
        else return countActiveDown

removeStreamingQuery ::
  L.Logger L.Hasura ->
  ServerMetrics ->
  PrometheusMetrics ->
  SubscriptionsState ->
  -- the query and the associated operation
  SubscriberDetails ->
  IO GranularPrometheusMetricsState ->
  Maybe OperationName ->
  IO ()
removeStreamingQuery logger serverMetrics prometheusMetrics subscriptionState (SubscriberDetails handlerId _ sinkId) _granularPrometheusMetricsState maybeOperationName = mask_ $ do
  -- We disregard the cohort key in the subscriber details because it is not
  -- updated atomically, and on certain race conditions may be incorrect.
  -- Instead, we recalculate it in this function.
  subscriberFound <-
    join
      $ STM.atomically
      $ do
        detM <- getQueryDet streamQMap
        case detM of
          Nothing -> return (pure False)
          Just (Poller cohorts pollerState ioState pollerId _parameterizedQueryHash operationNamesMap, allCohorts) -> do
            -- A subscriber that joined while its cohort's key advanced can be in two cohorts
            -- until they merge again (see the cohort map rebuild in pollStreamingQuery); its
            -- operation name is counted down once if it is in any of them.
            subscriberInPoller <- or <$> for allCohorts (isSubscriberOf sinkId)
            operationLeft <-
              if subscriberInPoller
                then leaveOperationName maybeOperationName operationNamesMap
                else pure False

            actions <- for allCohorts \cohort ->
              cleanHandlerC cohorts pollerState ioState pollerId cohort
            -- Counted down here rather than per cohort, for the same reason.
            let countActiveDown =
                  when subscriberInPoller
                    $ subscriptionLabel prometheusMetrics streamingSubscriptionLabel maybeOperationName
                    >>= GaugeVector.dec (submActiveSubscriptions $ pmSubscriptionMetrics prometheusMetrics)
                countPollerDown = when operationLeft $ countPollerOfOperation prometheusMetrics streamingSubscriptionLabel maybeOperationName GaugeVector.dec
            pure (mconcat actions >> countActiveDown >> countPollerDown >> pure subscriberInPoller)
  when subscriberFound $ liftIO $ do
    EKG.Gauge.dec $ smActiveSubscriptions serverMetrics
    EKG.Gauge.dec $ smActiveStreamingSubscriptions serverMetrics
  where
    streamQMap = _ssStreamQueryMap subscriptionState

    isSubscriberOf :: SubscriberId -> Cohort streamCursor -> STM.STM Bool
    isSubscriberOf subscriberId cohort =
      (||)
        <$> (isJust <$> TMap.lookup subscriberId (_cExistingSubscribers cohort))
        <*> (isJust <$> TMap.lookup subscriberId (_cNewSubscribers cohort))

    getQueryDet :: STMMap.Map BackendPollerKey (Poller streamCursor) -> STM.STM (Maybe (Poller streamCursor, [Cohort streamCursor]))
    getQueryDet subMap =
      STMMap.lookup handlerId subMap >>= traverse \poller -> do
        cohortsMap <- TMap.getMap (_pCohorts poller)
        pure (poller, toList cohortsMap)

    cleanHandlerC ::
      CohortMap (STM.TVar CursorVariableValues) ->
      STM.TVar PollerResponseState ->
      STM.TMVar PollerIOState ->
      PollerId ->
      Cohort (STM.TVar CursorVariableValues) ->
      STM.STM (IO ())
    cleanHandlerC cohortMap pollerState ioState pollerId cohort = do
      TMap.delete sinkId (_cExistingSubscribers cohort)
      TMap.delete sinkId (_cNewSubscribers cohort)

      cohortIsEmpty <- do
        existingIsEmpty <- TMap.null (_cExistingSubscribers cohort)
        newIsEmpty <- TMap.null (_cNewSubscribers cohort)

        pure (existingIsEmpty && newIsEmpty)

      let currentCohort :: Cohort (STM.TVar CursorVariableValues) -> Bool
          currentCohort candidate = _cCohortId cohort == _cCohortId candidate

      cohortMapEntries <- TMap.getMap cohortMap

      -- If this cohort is empty, we do a reverse lookup in the cohort map to find it,
      -- and delete it.
      -- We have to do this because the cohort key and cohort map are not updated
      -- atomically, and this has cause race conditions in certain scenarios,
      -- so we are being careful.
      when cohortIsEmpty do
        case find (currentCohort . snd) (HashMap.toList cohortMapEntries) of
          Just (key, _) -> TMap.delete key cohortMap
          Nothing -> pure ()

      handlerIsEmpty <- TMap.null cohortMap
      -- when there is no need for handler i.e,
      -- operation, take the ref for the polling thread to cancel it
      if handlerIsEmpty
        then do
          STMMap.delete handlerId streamQMap
          ioStateM <- STM.tryReadTMVar ioState
          return
            $
            -- deferred IO:
            case ioStateM of
              Just (PollerIOState threadRef installedPollerId) -> do
                Immortal.stop threadRef
                -- A poll of it that is still ending reports nothing to the per-operation gauges
                -- once the poller is forgotten.
                forgetPollerByOperation prometheusMetrics (unPollerId installedPollerId)
                liftIO $ do
                  pollerLastState <- STM.readTVarIO pollerState
                  when (pollerLastState == PRSError)
                    $ Prometheus.Gauge.dec
                    $ submActiveStreamingPollersInError
                    $ pmSubscriptionMetrics prometheusMetrics
                  Prometheus.Gauge.dec $ submActiveStreamingPollers $ pmSubscriptionMetrics prometheusMetrics
              -- This would seem to imply addStreamSubscriptionQuery broke or a bug
              -- elsewhere. Be paranoid and log:
              Nothing -> do
                forgetPollerByOperation prometheusMetrics (unPollerId pollerId)
                L.unLogger logger
                  $ L.UnstructuredLog L.LevelError
                  $ fromString
                  $ "In removeStreamingQuery no worker thread installed. Please report this as a bug: "
                  <> " poller_id: "
                  <> show handlerId
                  <> ", subscriber_id:"
                  <> show sinkId
        else return (pure ())

-- | An async action query whose relationships are referred to table in a source.
-- We need to generate an SQL statement with the action response and execute it
-- in the source database so as to fetch response joined with relationship rows.
-- For more details see Note [Resolving async action query]
data LiveAsyncActionQueryOnSource = LiveAsyncActionQueryOnSource
  { _laaqpCurrentLqId :: !SubscriberDetails,
    _laaqpPrevActionLogMap :: !ActionLogResponseMap,
    -- | An IO action to restart the live query poller with updated action log responses fetched from metadata storage
    -- Restarting a live query re-generates the SQL statement with new action log responses to send latest action
    -- response to the client.
    _laaqpRestartLq :: !(SubscriberDetails -> ActionLogResponseMap -> IO (Maybe SubscriberDetails))
  }

data LiveAsyncActionQueryWithNoRelationships = LiveAsyncActionQueryWithNoRelationships
  { -- | An IO action to send response to the websocket client
    _laaqwnrSendResponse :: !(ActionLogResponseMap -> IO ()),
    -- | An IO action to send "completed" message to the websocket client
    _laaqwnrSendCompleted :: !(IO ())
  }

data LiveAsyncActionQuery
  = LAAQNoRelationships LiveAsyncActionQueryWithNoRelationships
  | LAAQOnSourceDB LiveAsyncActionQueryOnSource

data AsyncActionQueryLive = AsyncActionQueryLive
  { _aaqlActionIds :: NonEmpty ActionId,
    -- | An IO action to send error message (in case of any exception) to the websocket client
    _aaqlOnException :: (QErr -> IO ()),
    _aaqlLiveExecution :: LiveAsyncActionQuery
  }

-- | A share-able state map which stores an async action live query with it's subscription operation id
type AsyncActionSubscriptionState = TMap.TMap OperationId AsyncActionQueryLive

addAsyncActionLiveQuery ::
  AsyncActionSubscriptionState ->
  OperationId ->
  NonEmpty ActionId ->
  (QErr -> IO ()) ->
  LiveAsyncActionQuery ->
  IO ()
addAsyncActionLiveQuery queriesState opId actionIds onException liveQuery =
  STM.atomically
    $ TMap.insert (AsyncActionQueryLive actionIds onException liveQuery) opId queriesState

removeAsyncActionLiveQuery ::
  AsyncActionSubscriptionState -> OperationId -> IO ()
removeAsyncActionLiveQuery queriesState opId =
  STM.atomically $ TMap.delete opId queriesState
