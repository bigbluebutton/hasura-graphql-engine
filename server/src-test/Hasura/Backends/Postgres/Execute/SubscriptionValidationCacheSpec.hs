-- Added by the BigBlueButton project (https://github.com/bigbluebutton/hasura-graphql-engine).
-- See BBB-CHANGES.md.
module Hasura.Backends.Postgres.Execute.SubscriptionValidationCacheSpec (spec) where

import Control.Concurrent (threadDelay)
import Control.Concurrent.Async (async, forConcurrently, wait)
import Control.Exception (ErrorCall (..), throwIO, try)
import Data.IORef (IORef, modifyIORef', newIORef, readIORef)
import Hasura.Backends.Postgres.Execute.SubscriptionValidationCache
import Hasura.Prelude
import Test.Hspec

spec :: Spec
spec = describe "Validation cache of the multiplexed queries" do
  let key = mkValidationKey ["default", "select 1"]
      counted :: IORef Int -> Either Text () -> IO (Either Text ())
      counted runs result = modifyIORef' runs (+ 1) >> pure result
      setup ttl = (,) <$> newValidationCache ttl 10 <*> newIORef 0

  it "tests the same query once" do
    (cache, runs) <- setup 60
    results <- replicateM 5 $ validateOnce cache key $ counted runs (Right ())
    results `shouldBe` replicate 5 (Right ())
    readIORef runs `shouldReturn` 1

  it "tests each value sent by the client" do
    (cache, runs) <- setup 60
    for_ ["a", "b", "a"] \value -> validateOnce cache (mkValidationKey ["select 1", value]) $ counted runs (Right ())
    readIORef runs `shouldReturn` 2

  it "does not mix up where one part of the key ends and the next starts" do
    mkValidationKey ["ab", "c"] `shouldNotBe` mkValidationKey ["a", "bc"]

  it "never remembers a failure" do
    (cache, runs) <- setup 60
    validateOnce cache key (counted runs $ Left "invalid") `shouldReturn` Left "invalid"
    validateOnce cache key (counted runs $ Right ()) `shouldReturn` Right ()
    readIORef runs `shouldReturn` 2

  it "makes who arrives during the test wait for it" do
    (cache, runs) <- setup 60
    results <- forConcurrently [1 .. 20 :: Int] \_ ->
      validateOnce cache key $ threadDelay 50000 >> counted runs (Right ())
    results `shouldBe` replicate 20 (Right ())
    readIORef runs `shouldReturn` 1

  it "releases who waits when the test throws" do
    (cache, runs) <- setup 60
    first <- async $ try @ErrorCall $ validateOnce cache key $ threadDelay 50000 >> throwIO (ErrorCall "boom")
    threadDelay 10000
    validateOnce cache key (counted runs $ Right ()) `shouldReturn` Right ()
    wait first `shouldReturn` (Left (ErrorCall "boom") :: Either ErrorCall (Either Text ()))
    readIORef runs `shouldReturn` 1

  it "tests again once the entry expired" do
    (cache, runs) <- setup 0.05
    for_ [1 .. 2 :: Int] \_ -> validateOnce cache key (counted runs $ Right ()) >> threadDelay 80000
    readIORef runs `shouldReturn` 2

  it "is disabled by a TTL of zero" do
    (cache, runs) <- setup 0
    replicateM_ 3 $ validateOnce cache key $ counted runs (Right ())
    readIORef runs `shouldReturn` 3

  it "keeps working past the maximum number of entries" do
    (cache, runs) <- setup 60
    for_ [1 .. 25 :: Int] \n -> validateOnce cache (mkValidationKey [tshow n]) $ counted runs (Right ())
    validateOnce cache (mkValidationKey ["25"]) (counted runs $ Right ()) `shouldReturn` Right ()
    readIORef runs `shouldReturn` 25
