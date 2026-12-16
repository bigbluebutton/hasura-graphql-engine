-- | Added by the BigBlueButton project (https://github.com/bigbluebutton/hasura-graphql-engine).
-- See BBB-CHANGES.md.
--
-- Before a subscription joins its poller, Hasura executes it once and discards the result, so that
-- a query that fails does not take down everyone multiplexed with it. When many clients start the
-- same subscriptions (a meeting starting, or reconnections) the same test is repeated once per
-- client. This cache remembers which ones passed, so that each is tested once.
module Hasura.Backends.Postgres.Execute.SubscriptionValidationCache
  ( ValidationCache,
    ValidationKey,
    mkValidationKey,
    newValidationCache,
    validateOnce,
    globalValidationCache,
  )
where

import Control.Concurrent.MVar
import Control.Exception (mask, onException)
import Crypto.Hash qualified as Crypto
import Data.ByteString (ByteString)
import Data.Either (isRight)
import Data.HashMap.Strict qualified as HashMap
import Data.Text qualified as T
import Data.Text.Encoding qualified as T
import GHC.Clock (getMonotonicTime)
import Hasura.Prelude
import System.Environment (lookupEnv)
import System.IO.Unsafe (unsafePerformIO)

-- | Digest of everything the outcome of the test depends on, except the session variables: they
-- come from the authentication hook, not from the client, and would make the key differ per user.
newtype ValidationKey = ValidationKey Text
  deriving newtype (Eq, Hashable, Show)

mkValidationKey :: [Text] -> ValidationKey
mkValidationKey parts =
  ValidationKey . tshow $ Crypto.hash @ByteString @Crypto.SHA256 $ T.encodeUtf8 $ T.concat
    -- the length of each part keeps ["ab", "c"] and ["a", "bc"] apart
    $ concatMap (\part -> [tshow (T.length part), ":", part]) parts

data Entry
  = -- | Passed. Seconds, in the monotonic clock, when it stops being trusted.
    Passed Double
  | -- | Being tested by another client. Filled with whether it passed.
    Testing (MVar Bool)

data ValidationCache = ValidationCache
  { -- | Seconds an entry is trusted after its last use. The cache is disabled when not positive.
    _vcTtl :: Double,
    _vcMaxEntries :: Int,
    _vcEntries :: MVar (HashMap ValidationKey Entry)
  }

newValidationCache :: Double -> Int -> IO ValidationCache
newValidationCache ttl maxEntries = ValidationCache ttl maxEntries <$> newMVar mempty

data Lookup = Known | Wait (MVar Bool) | Test (MVar Bool)

-- | Runs the test unless the same one passed recently. Who arrives while it is running waits for
-- its result. A failure is never cached: whoever was waiting runs their own test and gets their own
-- error.
validateOnce :: ValidationCache -> ValidationKey -> IO (Either e ()) -> IO (Either e ())
validateOnce ValidationCache {..} key test
  | _vcTtl <= 0 = test
  | otherwise = mask \restore -> do
      now <- getMonotonicTime
      found <- modifyMVar _vcEntries \entries -> case HashMap.lookup key entries of
        Just (Passed expiresAt)
          | now < expiresAt -> pure (HashMap.insert key (Passed $ now + _vcTtl) entries, Known)
        Just (Testing result) -> pure (entries, Wait result)
        _ -> do
          result <- newEmptyMVar
          pure (HashMap.insert key (Testing result) (makeRoom now entries), Test result)
      case found of
        Known -> pure $ Right ()
        Wait result -> restore (readMVar result) >>= bool (restore test) (pure $ Right ())
        Test result -> do
          let finish passed = do
                finishedAt <- getMonotonicTime
                modifyMVar_ _vcEntries
                  $ pure
                  . if passed
                    then HashMap.insert key (Passed $ finishedAt + _vcTtl)
                    else HashMap.delete key
                putMVar result passed
          outcome <- restore test `onException` finish False
          finish $ isRight outcome
          pure outcome
  where
    -- Only when full: drops what expired and, when that is not enough, everything that passed
    makeRoom now entries
      | HashMap.size entries < _vcMaxEntries = entries
      | HashMap.size fresh < _vcMaxEntries = fresh
      | otherwise = HashMap.filter isTesting entries
      where
        fresh = HashMap.filter (\case Passed expiresAt -> now < expiresAt; Testing _ -> True) entries
    isTesting = \case Passed _ -> False; Testing _ -> True

-- | The cache of this server. HASURA_GRAPHQL_SUBSCRIPTION_VALIDATION_CACHE_TTL sets the seconds an
-- entry is trusted after its last use: 3 hours by default, 0 disables the cache. Main evaluates this
-- before it clears the environment.
globalValidationCache :: ValidationCache
globalValidationCache = unsafePerformIO do
  ttl <- lookupEnv "HASURA_GRAPHQL_SUBSCRIPTION_VALIDATION_CACHE_TTL"
  newValidationCache (fromMaybe 10800 $ ttl >>= readMaybe) 20000
{-# NOINLINE globalValidationCache #-}
