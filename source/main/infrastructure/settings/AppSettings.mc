import Toybox.Lang;
import Toybox.Application;
import Toybox.Application.Properties;

/*
* Singleton class providing static access to application settings.
*
* Properties.getValue() returns null when the property store itself is absent,
* for example after it was cleared or dropped by a migration. Every read below
* treats null exactly like an unset value, so such a build reaches the existing
* configuration error view instead of the runtime's "Unexpected Type Error".
*/
class AppSettings {

    // Singleton accessor
    // is private and only used by the static accessors for each setting
    private static var _instance as AppSettings?;
    private static function get() as AppSettings {
        if( _instance == null ) {
            _instance = new AppSettings();
        }
        return _instance as AppSettings;
    }

    // Static accessors for all values
    public static function getUrl() as String { return get().url; }
    public static function getSitemap() as String { return get().sitemap; }
    public static function supportsRestApi() as Boolean { return get().vSupportsRESTAPI; }
    public static function suppressEmptyResponseExceptions() as Boolean { return get().vSuppressEmtpyResponses; }
    public static function supportsWebhook() as Boolean { return get().vSupportsWebHook; }
    public static function getWebhook() as String { return get().webhook; }
    public static function needsBasicAuth() as Boolean { return get().vNeedsBasicAuth; }
    public static function getUser() as String { return get().user; }
    public static function getPassword() as String { return get().password as String; }
    public static function getPollingInterval() as Number { return get().pollingInterval; }
    public static function getPostCommandHoldTimeMillis() as Number { return get().postCommandHoldTimeMillis; }
    public static function useInstantViewTransitions() as Boolean { return get().vUseInstantViewTransitions; }

    // Prefix of the server-specific settings
    // Currently only index=0 is supported (e.g. url_0),
    // but in future there will be support for multiple servers
    private var _index as Number = 0;
    private const URL_PREFIX = "url_";
    private const SITEMAP_PREFIX = "sitemap_";
    private const USER_PREFIX = "user_";
    private const PASSWORD_PREFIX = "password_";
    private const RESTAPI_PREFIX = "restapi_";
    private const SUPPRESS_EMRES_PREFIX = "suppressEmptyResponseExceptions_";
    private const WEBHOOK_PREFIX = "webhook_";
    private const INTERVAL_PREFIX = "pollingInterval_";
    private const POST_COMMAND_HOLD_TIME_PREFIX = "postCommandHoldTime_";

    // Defaults declared in resources/settings/settings.xml. They are used when
    // Properties.getValue() returns null, so an absent property behaves like
    // an unset one.
    private const DEFAULT_SUPPORTS_REST_API as Boolean = true;
    private const DEFAULT_SUPPRESS_EMPTY_RESPONSES as Boolean = false;
    private const DEFAULT_POLLING_INTERVAL as Number = 3000;
    private const DEFAULT_POST_COMMAND_HOLD_TIME_MILLIS as Number = 0;

    // The constructor stores all settings in the following
    // variables. They need to be public, because otherwise
    // the static accessors cannot access them
    public var url as String;
    public var sitemap as String;
    public var vSupportsRESTAPI as Boolean = false;
    public var vSuppressEmtpyResponses as Boolean = false;
    public var vSupportsWebHook as Boolean = false;
    public var webhook as String = "";
    public var vNeedsBasicAuth as Boolean = false;
    public var user as String;
    public var password as String?;
    public var pollingInterval as Number;
    public var postCommandHoldTimeMillis as Number;
    public var vUseInstantViewTransitions as Boolean = false;

    /* Config to be set for sideloading a build
       (sideloaded builds do not support settings configuration via UI)
    public var url as String = "http://net-nas-1:8080/";
    public var sitemap as String = "garmin_stress";
    public var vSupportsRESTAPI as Boolean = true;
    public var pollingInterval as Number = 0;
    public var user as String = "";
    */

    /*
    * Constructor.
    * Loads all application settings at initialization.
    * To support multiple servers in the future, this should be refactored
    * to load settings dynamically when a new server is selected.
    */
    private function initialize() {
        // Read the server URL
        url = getString(
            URL_PREFIX + _index,
            Application.loadResource( Rez.Strings.ErrorConfigUrlMissing ) as String
        );
        // Other code assumes the server URL ends with a slash (e.g., https://home.myopenhab.org/).
        // If it’s missing, append one here.
        var lastChar = url.substring( url.length()-1, null );
        if( lastChar != null && ! lastChar.equals( "/" ) ) {
            url += "/";
        }

        // Sitemap name
        sitemap = getString(
            SITEMAP_PREFIX + _index,
            Application.loadResource( Rez.Strings.ErrorConfigSitemapMissing ) as String
        );
        
        // Check if native REST APIs are activated in the settings ...
        vSupportsRESTAPI = booleanOrDefault(
            Properties.getValue( RESTAPI_PREFIX + _index ) as Boolean?,
            DEFAULT_SUPPORTS_REST_API
        );
        if( ! vSupportsRESTAPI ) {
            // ... and if not, check if a Webhook has been configured.
            webhook = stringOrDefault(
                Properties.getValue( WEBHOOK_PREFIX + _index ) as String?,
                ""
            );
            vSupportsWebHook = ! webhook.equals( "" );
        }

        // Should we suppress empty responses?
        vSuppressEmtpyResponses = booleanOrDefault(
            Properties.getValue( SUPPRESS_EMRES_PREFIX + _index ) as Boolean?,
            DEFAULT_SUPPRESS_EMPTY_RESPONSES
        );

        // User and password for basic authentication
        user = stringOrDefault(
            Properties.getValue( USER_PREFIX + _index ) as String?,
            ""
        );
        if( ! user.equals( "" ) ) {
            vNeedsBasicAuth = true;
            password = getString(
                PASSWORD_PREFIX + _index,
                Application.loadResource( Rez.Strings.ErrorConfigPasswordMissing ) as String
            );
        }
        
        // The polling interval defines how often sitemap data is polled
        pollingInterval = numberOrDefault(
            Properties.getValue( INTERVAL_PREFIX + _index ) as Number?,
            DEFAULT_POLLING_INTERVAL
        );

        // The hold time defines the amount of time (in ms) for which a state remains locked
        // after a command has been sent. 0 disables the hold.
        postCommandHoldTimeMillis = numberOrDefault(
            Properties.getValue( POST_COMMAND_HOLD_TIME_PREFIX + _index ) as Number?,
            DEFAULT_POST_COMMAND_HOLD_TIME_MILLIS
        );

        // E2E-only seam, read once with the rest of the settings so presenting
        // a menu does not touch the property store.
        vUseInstantViewTransitions = readInstantViewTransitions();
    }

    /*
     * E2E-only instant-transition seam.
     *
     * The harness compiles ``e2eInstantTransitions`` into the generated
     * settings override for E2E builds; the property is deliberately absent
     * from ``resources/settings`` because that file ships. Reading an
     * undeclared property raises instead of returning null (#442), so a
     * catchable failure is treated as "not requested" - the normal case for
     * every build that is not an E2E build.
     *
     * Public so the unit tier can pin the absent-key path without building a
     * property store.
     */
    (:debug)
    public static function readInstantViewTransitions() as Boolean {
        try {
            var value = Properties.getValue( "e2eInstantTransitions" ) as Boolean?;
            return booleanOrDefault( value, false );
        } catch( ex ) {
            return false;
        }
    }
    (:release)
    public static function readInstantViewTransitions() as Boolean {
        return false;
    }

    // Helper function that reads a string setting and throws an error if it
    // is not set. A null value (absent property store) counts as not set.
    private function getString( name as String, errorMessage as String ) as String {
        return requireNonEmptyString(
            Properties.getValue( name ) as String?,
            errorMessage
        );
    }

    /*
     * Returns the given value, or throws a ConfigException if it is null
     * (property store absent) or empty. Public so the unit tier can pin the
     * null case without a property store or a simulator.
     */
    public static function requireNonEmptyString(
        value as String?,
        errorMessage as String
    ) as String {
        if( value == null ) {
            throw new ConfigException( errorMessage );
        }
        var text = value as String;
        if( text.equals( "" ) ) {
            throw new ConfigException( errorMessage );
        }
        return text;
    }

    // Null-tolerant reads for the optional settings. A null value means the
    // property store is absent and the declared default applies.
    public static function stringOrDefault( value as String?, fallback as String ) as String {
        return value != null ? value as String : fallback;
    }

    public static function booleanOrDefault( value as Boolean?, fallback as Boolean ) as Boolean {
        return value != null ? value as Boolean : fallback;
    }

    public static function numberOrDefault( value as Number?, fallback as Number ) as Number {
        return value != null ? value as Number : fallback;
    }
}
