import Toybox.Lang;
import Toybox.Test;

/*
 * Unit tests for the E2E-only sitemap-age seam in `SitemapStore`.
 *
 * An E2E scenario forces the cached sitemap's age by setting
 * `e2eSitemapAgeOffsetSeconds` in the harness-generated settings override.
 * These tests pin the arithmetic behind that seam: a negative offset must
 * force "fresh", a positive one "stale", and zero must leave the raw age
 * unchanged. Negative values are deliberate, not an error.
 *
 * They do not test the clock or the error classification; those stay in the
 * E2E tier, which runs the real app. The property read is pinned here for the
 * absent-key case only: the property is undeclared outside the harness
 * override, and reading an undeclared property raises rather than returning
 * null (#442).
 */
(:test)
class SitemapAgeTests {

    (:test)
    static function negativeOffsetForcesFresh( logger as Test.Logger ) as Boolean {
        // A sitemap that is minutes old still counts as fresh.
        var raw = 600;
        var offset = -660;
        logger.debug( "raw=" + raw + " offset=" + offset );
        Test.assertEqualMessage( -60, SitemapStore.applySitemapAgeOffset( raw, offset ),
            "negative offset arithmetic" );
        Test.assertMessage( SitemapStore.isAgeWithinExpiry(
                raw, offset, BaseConfig.STATE_EXPIRATION_TIME ),
            "a negative offset must force a fresh result" );
        return true;
    }

    (:test)
    static function zeroOffsetKeepsTheRawAge( logger as Test.Logger ) as Boolean {
        logger.debug( "zero offset" );
        Test.assertEqualMessage( 5, SitemapStore.applySitemapAgeOffset( 5, 0 ),
            "zero offset arithmetic" );
        Test.assertMessage( SitemapStore.isAgeWithinExpiry(
                9, 0, BaseConfig.STATE_EXPIRATION_TIME ),
            "9 s is inside the 10 s window" );
        Test.assertMessage( ! SitemapStore.isAgeWithinExpiry(
                10, 0, BaseConfig.STATE_EXPIRATION_TIME ),
            "10 s is at the expiry boundary and not fresh" );
        return true;
    }

    (:test)
    static function positiveOffsetForcesStale( logger as Test.Logger ) as Boolean {
        Test.assertEqualMessage( 65, SitemapStore.applySitemapAgeOffset( 5, 60 ),
            "positive offset arithmetic" );
        Test.assertMessage( ! SitemapStore.isAgeWithinExpiry(
                5, 60, BaseConfig.STATE_EXPIRATION_TIME ),
            "a positive offset must force a stale result" );
        Test.assertMessage( ! SitemapStore.isAgeWithinExpiry(
                0, 60, BaseConfig.STATE_EXPIRATION_TIME ),
            "even a just-received sitemap is stale with a positive offset" );
        return true;
    }

    // The unit build has no harness settings override, so the E2E-only
    // property is undeclared here. Properties.getValue() raises for that
    // case; the seam must report "no offset" instead of letting the
    // exception escape into the sitemap error handler.
    (:test)
    static function anAbsentOffsetPropertyYieldsZero( logger as Test.Logger ) as Boolean {
        logger.debug( "reading the undeclared e2e age offset" );
        Test.assertEqualMessage( 0, SitemapStore.sitemapAgeOffsetSeconds(),
            "an absent offset property must yield zero" );
        return true;
    }

    (:test)
    static function theBoundaryUsesTheConfiguredExpiry( logger as Test.Logger ) as Boolean {
        Test.assertMessage( SitemapStore.isAgeWithinExpiry(
                5, 4, BaseConfig.STATE_EXPIRATION_TIME ),
            "5 + 4 = 9 is fresh" );
        Test.assertMessage( ! SitemapStore.isAgeWithinExpiry(
                5, 5, BaseConfig.STATE_EXPIRATION_TIME ),
            "5 + 5 = 10 is not fresh" );
        return true;
    }
}
