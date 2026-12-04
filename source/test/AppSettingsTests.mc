import Toybox.Lang;
import Toybox.Test;

/*
 * Unit tests for the null handling in `AppSettings`.
 *
 * `Properties.getValue()` returns null when the property store is absent.
 * The app must treat such a value exactly like an unset one: the optional
 * settings fall back to the defaults declared in `resources/settings`, and a
 * required setting raises the `ConfigException` that produces the
 * configuration error view. These tests call the pure helpers `initialize()`
 * uses, so they need neither a property store nor a simulator run; the actual
 * error view stays in the E2E tier.
 */
(:test)
class AppSettingsTests {

    (:test)
    static function anAbsentRequiredStringThrowsConfigException( logger as Test.Logger ) as Boolean {
        logger.debug( "null and empty required strings" );
        Test.assertMessage(
            throwsConfigException( null ),
            "a null required string must throw ConfigException" );
        Test.assertMessage(
            throwsConfigException( "" ),
            "an empty required string must throw ConfigException" );
        Test.assertMessage(
            ! throwsConfigException( "value" ),
            "a set required string must be returned" );
        return true;
    }

    (:test)
    static function anAbsentOptionalStringBehavesLikeAnUnsetOne( logger as Test.Logger ) as Boolean {
        Test.assertEqualMessage( "", AppSettings.stringOrDefault( null, "" ), "null string" );
        Test.assertEqualMessage( "", AppSettings.stringOrDefault( "", "" ), "empty string" );
        Test.assertEqualMessage( "hook", AppSettings.stringOrDefault( "hook", "" ), "set string" );
        return true;
    }

    (:test)
    static function anAbsentBooleanUsesTheDeclaredDefault( logger as Test.Logger ) as Boolean {
        Test.assertEqualMessage( true, AppSettings.booleanOrDefault( null, true ),
            "null restapi falls back to true" );
        Test.assertEqualMessage( false, AppSettings.booleanOrDefault( null, false ),
            "null suppress-empty falls back to false" );
        Test.assertEqualMessage( false, AppSettings.booleanOrDefault( false, true ),
            "an explicit false is not the default" );
        Test.assertEqualMessage( true, AppSettings.booleanOrDefault( true, false ),
            "an explicit true is not the default" );
        return true;
    }

    (:test)
    static function anAbsentNumberUsesTheDeclaredDefault( logger as Test.Logger ) as Boolean {
        Test.assertEqualMessage( 3000, AppSettings.numberOrDefault( null, 3000 ),
            "null polling interval falls back to 3000" );
        Test.assertEqualMessage( 0, AppSettings.numberOrDefault( null, 0 ),
            "null post-command hold time falls back to 0" );
        Test.assertEqualMessage( 0, AppSettings.numberOrDefault( 0, 3000 ),
            "an explicit zero is not the default" );
        Test.assertEqualMessage( 5000, AppSettings.numberOrDefault( 5000, 3000 ),
            "an explicit value is not the default" );
        return true;
    }

    // The unit build has no harness settings override, so the E2E-only
    // property is undeclared here. Properties.getValue() raises for that
    // case; the seam must report "not requested" instead of letting the
    // exception escape into the view switch.
    (:test)
    static function anAbsentInstantTransitionFlagKeepsTheBlink( logger as Test.Logger ) as Boolean {
        logger.debug( "reading the undeclared e2e instant-transition flag" );
        Test.assertMessage( ! AppSettings.readInstantViewTransitions(),
            "an absent flag must keep the blink transition" );
        return true;
    }

    private static function throwsConfigException( value as String? ) as Boolean {
        try {
            AppSettings.requireNonEmptyString( value, "missing" );
        } catch( ex ) {
            return ex instanceof ConfigException;
        }
        return false;
    }
}
