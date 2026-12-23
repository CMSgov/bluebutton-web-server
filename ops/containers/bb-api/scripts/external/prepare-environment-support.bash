gonogo () {
    STEP=$1
    result=$?
    if [[ $result == 0 ]]; then
        echo "✅ OK: $STEP"
        return 0
    else
        echo "⛔ BADNESS: $STEP - $result"
        exit 1
    fi
}

########################################
# check_valid_env
# Makes sure we have one of the four valid
# execution environments for this script
check_valid_env () {
    if [[ "${bfd}" == "local" ]]; then
        : # This is a no-op.
    #####
    # TEST
    elif [[ "${bfd}" == "test" ]]; then
        :
    #####
    # SBX
    elif [[ "${bfd}" == "sbx" ]]; then
        :
    ##### 
    # PROD
    elif [[ "${bfd}" == "prod" ]]; then
        :
    #####
    # ERR
    else
        echo "⛔ 'bfd' must be set to 'local', 'test', 'sbx', or 'prod'."
        echo "⛔ 'bfd' is currently set to '${bfd}'."
        echo "Exiting."
        return 1
    fi 

    return 0
}

########################################
# check_env_preconditions
# Certain minimal things must be true in order to proceed.
check_env_preconditions () {
    if [[ "${TARGET_ENV}" == "local" ]]; then
        if [ "${bfd}" != "local" ]; then
            if [ -z ${KION_ACCOUNT_ALIAS} ]; then
                echo "You must run 'kion f <alias>' before 'make run bfd=${bfd}'."
                echo "Exiting."
                return 1
            fi
        fi
        # https://stackoverflow.com/questions/3601515/how-to-check-if-a-variable-is-set-in-bash
        if [ -z ${bfd} ]; then
            echo "'bfd' not set. Cannot retrieve certs."
            echo "'bfd' must be one of 'local', 'test', or 'sbx'."
            echo "For example:"
            echo "  make run-local bfd=test"
            echo "Exiting."
            return 1
        fi
    fi
    return 0
}

########################################
# load_env_vars
# By definition, this should only be used when TARGET_ENV == "local" or "codebuild"
# We should not be getting variables in this manner when we are running
# in a production-like environment.
load_env_vars () {
    if [[ "$TARGET_ENV" == "local" || "$TARGET_ENV" == "codebuild" ]]; then
        export AWS_ACCESS_KEY_ID="${AWS_ACCESS_KEY_ID}"
        export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
        export AWS_SECRET_ACCESS_KEY="${AWS_SECRET_ACCESS_KEY}"
        export AWS_SESSION_TOKEN="${AWS_SESSION_TOKEN}"
        export BB2_SERVER_STD2FILE=''
        export BB20_ENABLE_REMOTE_DEBUG="${BB20_ENABLE_REMOTE_DEBUG:-true}"
        export BB20_REMOTE_DEBUG_WAIT_ATTACH="${BB20_REMOTE_DEBUG_WAIT_ATTACH:-false}"
        export DATABASES_CUSTOM="${DATABASES_CUSTOM:-postgres://postgres:toor@db:5432/bluebutton}"
        export DJANGO_FHIR_CERTSTORE="${DJANGO_FHIR_CERTSTORE:-/tmp/certstore}"
        export DJANGO_LOG_JSON_FORMAT_PRETTY="${DJANGO_LOG_JSON_FORMAT_PRETTY:-true}"
        export DJANGO_SECRET_KEY=$(openssl rand -hex 32)
        export DJANGO_SECURE_SESSION="${DJANGO_SECURE_SESSION:-false}"
        export DJANGO_SETTINGS_MODULE="${DJANGO_SETTINGS_MODULE:-hhs_oauth_server.settings.base}"
        export DJANGO_USER_ID_ITERATIONS="${DJANGO_USER_ID_ITERATIONS:-2}"
        export DJANGO_USER_ID_SALT="${DJANGO_USER_ID_SALT:-6E6F747468657265616C706570706572}"
        export FHIR_URL_SBX="${FHIR_URL_SBX:-https://prod-sbx.fhir.bfd.cmscloud.local}"
        export FHIR_URL_TEST="${FHIR_URL_TEST:-https://test.fhir.bfd.cmscloud.local}"
        export FHIR_URL_V3_SBX="${FHIR_URL_V3_SBX:-https://sandbox.fhirv3.bfd.cmscloud.local}"
        export FHIR_URL_V3_TEST="${FHIR_URL_V3_TEST:-https://test.fhirv3.bfd.cmscloud.local}"
        export OAUTHLIB_INSECURE_TRANSPORT="${OAUTHLIB_INSECURE_TRANSPORT:-true}"
        export POSTGRES_DB="${POSTGRES_DB:-bluebutton}"
        export POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-toor}"
        export POSTGRES_PORT="${POSTGRES_PORT:-5432}"
        export RUNNING_IN_LOCAL_STACK="${RUNNING_IN_LOCAL_STACK:-true}"
        export SUPER_USER_EMAIL="${SUPER_USER_EMAIL:-bluebutton@example.com}"
        export SUPER_USER_NAME="${SUPER_USER_NAME:-root}"
        export SUPER_USER_PASSWORD="${SUPER_USER_PASSWORD:-blue123}"
        export MIGRATE="${MIGRATE}"
        export COLLECTSTATIC="${COLLECTSTATIC}"
        export ITS_LOG_API_ENABLED="${ITS_LOG_API_ENABLED:-false}"
        export ITSLOG_APIKEY="${ITSLOG_APIKEY}"
        return 0
    else
        echo "⛔ Cannot load env vars for non-local environments."
        return 1
    fi
}

########################################
# check_env_after_setup
# After setting up the env, we need to make sure that one or two
# variables are now present that would not have been otherwise.
check_env_after_setup () {
    if [ "${TARGET_ENV}" == "local" ]; then
        if [ -z ${OAUTHLIB_INSECURE_TRANSPORT} ]; then
            echo "⛔ We need insecure transport when running locally."
            echo "⛔ OAUTHLIB_INSECURE_TRANSPORT was not set to true."
            echo "⛔ Something went badly wrong."
            echo "⛔ Exiting."
            return 1
        fi
    fi
    return 0
}

########################################
# set_bfd_urls
# Make sure we have the right BFD URLs for testing against.
set_bfd_urls () {
    ############
    # LOCAL
    if [[ "${bfd}" == "local" ]]; then
        echo "⚠️  No FHIR URLs set for local testing."
        echo "   There are no mock BFD endpoints for local testing at this time."
        export LOCAL_TESTING_TARGET="local"
    ############
    # TEST
    elif [[ "${bfd}" == "test" ]]; then
        FHIR_URL="${FHIR_URL_TEST}"
        FHIR_URL_V3="${FHIR_URL_V3_TEST}"
        LOCAL_TESTING_TARGET="test"
    ############
    # SBX
    elif [[ "${bfd}" == "sbx" ]]; then
        FHIR_URL="${FHIR_URL_SBX}"
        FHIR_URL_V3="${FHIR_URL_V3_SBX}"
        # FIXME: Do we use "impl" or "sbx"? ...
        LOCAL_TESTING_TARGET="impl"
    ############
    # PROD
    elif [[ "${bfd}" == "prod" ]]; then
        echo "⛔ no way to set BFD urls for prod when running locally"
        return 1
    fi

    return 0
}

########################################
# retrieve_bfd_certs
# Download the certs from the secrets store.
# Put them in a "BB2 config directory" in the developer's
# home directory. This keeps them out of the tree.

# This variable determines if we're going to fetch
# cert/salt values from the secret manager.
# We assume yes, but set it to `no` when running fully locally.
export CERT_AND_SALT="YES"

retrieve_bfd_certs () {
    if [[ "${bfd}" == "local" ]]; then
        KEY_TEMP=$(mktemp)
        CERT_TEMP=$(mktemp)
        echo "🦄 Running locally. Generating bogus BFD certs."
        unset BFD_CERT_PEM_B64
        unset BFD_KEY_PEM_B64
        openssl req -x509 -newkey rsa:4096 \
            -keyout $KEY_TEMP \
            -out $CERT_TEMP \
            -sha256 \
            -days 3650 \
            -nodes \
            -subj "/C=XX/ST=StateName/L=CityName/O=CompanyName/OU=CompanySectionName/CN=CommonNameOrHostname" \
            >/dev/null 2>&1
        _BFD_KEY_PEM_B64=$(<$KEY_TEMP)
        export BFD_KEY_PEM_B64=$(echo "${_BFD_KEY_PEM_B64}" | base64)
        _BFD_CERT_PEM_B64=$(<$CERT_TEMP)
        export BFD_CERT_PEM_B64=$(echo "${_BFD_CERT_PEM_B64}" | base64)
        rm -f $KEY_TEMP
        rm -f $CERT_TEMP
    elif [[ "${bfd}" == "test" ]]; then
        echo "🆗 BFD for test"
        export BFD_CERT_PEM_B64=$(aws secretsmanager get-secret-value \
            --secret-id /bb2/local_integration_tests/fhir_client/certstore/local_integration_tests_certificate_test \
            --query 'SecretString' \
            --output text)
        add_mask_if_codebuild "$BFD_CERT_PEM_B64"
        export BFD_KEY_PEM_B64=$(aws secretsmanager get-secret-value \
            --secret-id /bb2/local_integration_tests/fhir_client/certstore/local_integration_tests_private_key_test \
            --query 'SecretString' \
            --output text)
        add_mask_if_codebuild "$BFD_KEY_PEM_B64"
    elif [[ "${bfd}" == "sbx" ]]; then
        echo "🆗 BFD for sbx"
        export BFD_CERT_PEM_B64=$(aws secretsmanager get-secret-value \
            --secret-id /bb2/local_integration_tests/fhir_client/certstore/local_integration_tests_certificate \
            --query 'SecretString' \
            --output text)
        add_mask_if_codebuild "$BFD_CERT_PEM_B64"
        export BFD_KEY_PEM_B64=$(aws secretsmanager get-secret-value \
            --secret-id /bb2/local_integration_tests/fhir_client/certstore/local_integration_tests_private_key \
            --query 'SecretString' \
            --output text)
        add_mask_if_codebuild "$BFD_KEY_PEM_B64"
    elif [[ "${bfd}" == "prod" ]]; then
        echo "⛔ Fetching BFD certs for prod target not supported locally."
        return 1
    fi

    return 0
}

########################################
# verify_certs
verify_certs() {
    echo "🟦 Verifying BFD certificates are loaded..."
    
    : "${BFD_CERT_PEM_B64:?⛔ ERROR: BFD_CERT_PEM_B64 is empty or not set.}"
    : "${BFD_KEY_PEM_B64:?⛔ ERROR: BFD_KEY_PEM_B64 is empty or not set.}"
    
    echo "🆗 BFD certificates verified."
    return 0
}

########################################
# configure_slsx
# How do we want to authenticate? Mock or live?
configure_slsx () {
    if [ "${auth}" = "mock" ]; then
        echo "🆗 Running locally. Not retrieving salt."
        export DJANGO_USER_ID_SALT="6E6F747468657265616C706570706572"
        export DJANGO_USER_ID_ITERATIONS="2"
        DJANGO_MEDICARE_SLSX_REDIRECT_URI="http://localhost:8000/mymedicare/sls-callback"
        DJANGO_MEDICARE_SLSX_LOGIN_URI="http://localhost:8080/sso/authorize?client_id=bb2api"

        if [[ "${TARGET_ENV}" == "codebuild" ]]; then
            MSLSX_HOST="localhost"
        else
            MSLSX_HOST="mslsx"
        fi

        DJANGO_SLSX_HEALTH_CHECK_ENDPOINT="http://${MSLSX_HOST}:8080/health"
        DJANGO_SLSX_TOKEN_ENDPOINT="http://${MSLSX_HOST}:8080/sso/session"
        DJANGO_SLSX_SIGNOUT_ENDPOINT="http://${MSLSX_HOST}:8080/sso/signout"
        DJANGO_SLSX_USERINFO_ENDPOINT="http://${MSLSX_HOST}:8080/v1/users"
        DJANGO_SLSX_RELATIONSHIPS_ENDPOINT="http://${MSLSX_HOST}:8080/account/api/proxy/relationship?my-position=user"
        
        DJANGO_SLSX_CLIENT_ID=bb2api
        DJANGO_SLSX_CLIENT_SECRET="xxxxx"
        DJANGO_PASSWORD_HASH_ITERATIONS="200000"

        DJANGO_SLSX_VERIFY_SSL_INTERNAL="False"

        return 0
    elif [ "${bfd}" = "test" ]; then
        echo "🆗 Retrieving salt/client values for '${bfd}'."
    elif [ "${bfd}" = "sbx" ] || [ "${bfd}" = "prod" ]; then
        echo "🆗 Retrieving salt/client values for '${bfd}'."
    else
        echo "⛔ bfd must be set to 'test', 'sbx', or 'prod'."
        echo "  bfd is currently set to '${bfd}'."
        echo "  Exiting."
        return -2
    fi


    # Dependent upon if we want to use the sls imp or test environment
    # Used as a command line arg upon startup - will be imp by default
    if [ "${sls}" = "test" ] || [ "${sls}" = "imp" ]; then
        # The secret id is dependent on the sls environment
        DJANGO_SECRET_ID=$([ "${sls}" = "test" ] && echo "/bb2/test/app/slsx_client_secret" || echo "/bb2/test/app/slsx_imp_client_secret")
        export DJANGO_SLSX_CLIENT_SECRET=$(aws secretsmanager get-secret-value --secret-id ${DJANGO_SECRET_ID} --query 'SecretString' --output text)
        add_mask_if_codebuild "$DJANGO_SLSX_CLIENT_SECRET"
        # These seem to be the same regardless of the env (test or sbx).
        export DJANGO_USER_ID_SALT=$(aws secretsmanager get-secret-value --secret-id /bb2/test/app/django_user_id_salt --query 'SecretString' --output text)
        add_mask_if_codebuild "$DJANGO_USER_ID_SALT"
        export DJANGO_USER_ID_ITERATIONS=$(aws secretsmanager get-secret-value --secret-id /bb2/test/app/django_user_id_iterations --query 'SecretString' --output text)
        add_mask_if_codebuild "$DJANGO_USER_ID_ITERATIONS"
        export DJANGO_PASSWORD_HASH_ITERATIONS=$(aws secretsmanager get-secret-value --secret-id /bb2/test/app/django_password_hash_iterations --query 'SecretString' --output text)
        add_mask_if_codebuild "$DJANGO_PASSWORD_HASH_ITERATIONS"
        # TODO: When we have the sandbox info for HETS, we'll likely need to separate these out into their own conditional block
        export HETS_NPI=$(aws secretsmanager get-secret-value --secret-id /bb2/test/app/hets_npi --query 'SecretString' --output text)
        add_mask_if_codebuild "$HETS_NPI"
        export HETS_SUBMITTER_ID=$(aws secretsmanager get-secret-value --secret-id /bb2/test/app/hets_submitter_id --query 'SecretString' --output text)
        add_mask_if_codebuild "$HETS_SUBMITTER_ID"
        export HETS_MIME_URL=$(aws secretsmanager get-secret-value --secret-id /bb2/test/app/hets_mime_url --query 'SecretString' --output text)
        add_mask_if_codebuild "$HETS_MIME_URL"

        export HETS_CERT_B64_ENCODED=$(aws secretsmanager get-secret-value --secret-id /bb2/test/hets/hets_cert_pem_b64 --query 'SecretString' --output text)
        add_mask_if_codebuild "$HETS_CERT_B64_ENCODED"
        export HETS_KEY_B64_ENCODED=$(aws secretsmanager get-secret-value --secret-id /bb2/test/hets/hets_key_b64 --query 'SecretString' --output text)
        add_mask_if_codebuild "$HETS_KEY_B64_ENCODED"

        export DJANGO_MEDICARE_SLSX_REDIRECT_URI="http://localhost:8000/mymedicare/sls-callback"
        # The client id is the same for both imp and test
        export DJANGO_SLSX_CLIENT_ID="bb2api"
        export DJANGO_MEDICARE_SLSX_LOGIN_URI="https://${sls}.medicare.gov/sso/authorize?client_id=bb2api"
        export DJANGO_SLSX_TOKEN_ENDPOINT="https://${sls}.medicare.gov/sso/session"
        export DJANGO_SLSX_SIGNOUT_ENDPOINT="https://${sls}.medicare.gov/sso/signout"
        export DJANGO_SLSX_HEALTH_CHECK_ENDPOINT="https://${sls}.accounts.cms.gov/health"
        export DJANGO_SLSX_USERINFO_ENDPOINT="https://${sls}.accounts.cms.gov/v1/users"
        export DJANGO_SLSX_RELATIONSHIPS_ENDPOINT="https://${sls}.medicare.gov/account/api/proxy/relationship?my-position=user"
        # SSL verify for internal endpoints can't currently use SSL verification (this may change in the future)
        export DJANGO_SLSX_VERIFY_SSL_INTERNAL="False"
        export DJANGO_SLSX_VERIFY_SSL_EXTERNAL="True"
    else
        echo "⛔ sls must be set to 'test' or 'imp'."
        echo "  sls is currently set to '${sls}'."
        echo "  Exiting."
        return -2
    fi

    echo "✅ set_sls_credentials"
}

# Needed to add this for Asymmetric Auth and CAN integration tests. 
# The generation of keypairs is necessary here for cross process functionality
# apps/wellknown/views/jwks.py does generate a key of its own if the JWKS keys are unset, but those only live in the memory of the process that created it
# This is needed to work around those cases as it will set the key before the stack is up
configure_integration_credentials_if_local () {
    if [[ "${TARGET_ENV}" == "local" || "${TARGET_ENV}" == "codebuild" ]]; then
            # Deployed environments (test, sandbox, prod) get these from AWS Secrets Manager instead.
            if [ -z "${JWKS_PRIVATE_KEY_PEM_RSA}" ]; then
                export JWKS_PRIVATE_KEY_PEM_RSA=$(openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 2>/dev/null)
                add_mask_if_codebuild "$JWKS_PRIVATE_KEY_PEM_RSA"
            fi
            if [ -z "${JWKS_PRIVATE_KEY_PEM_EC}" ]; then
                export JWKS_PRIVATE_KEY_PEM_EC=$(openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-384 2>/dev/null)
                add_mask_if_codebuild "$JWKS_PRIVATE_KEY_PEM_EC"
            fi
            echo "✅ generating local JWKS keypairs"
        if [ "${CAN_INTEGRATION_TEST}" == "true" ]; then
            export CLEAR_CLIENT_SECRET=$(aws secretsmanager get-secret-value --secret-id csp/clear_client_secret --query 'SecretString' --output text)
            add_mask_if_codebuild "$CLEAR_CLIENT_SECRET"
            export CLEAR_CLIENT_ID=$(aws secretsmanager get-secret-value --secret-id csp/clear_client_id --query 'SecretString' --output text)
            add_mask_if_codebuild "$CLEAR_CLIENT_ID"

            echo "✅ set_CAN_integration_credentials"
        fi
    fi
}

########################################
# cleanup_docker_stack
# We can't run the stack twice. (Or, it isn't configured to run twice
# with this tooling *yet*.) This walks the open images and closes anything
# that looks like ours. It doesn't *really* know, so if you are doing other work,
# this will probably close things. In short: if you have a `postgres` container, this
# function will try and stop ALL docker containers.
cleanup_docker_stack () {

    if [ "${TARGET_ENV}" == "local" ]; then
        echo "🆗 Cleaning up local docker stack."
        DOCKER_PS=$(docker ps -q)
        TAKE_IT_DOWN="NO"
        for id in $DOCKER_PS; do
            NAME=$(docker inspect --format '{{.Config.Image}}' $id)
            if [[ "${NAME}" =~ "postgres" ]]; then
                echo "🤔 I think things are still running. Bringing the stack down."
                TAKE_IT_DOWN="YES"
            fi
        done

        if [ "${TAKE_IT_DOWN}" = "YES" ]; then
            for id in $DOCKER_PS; do
                echo "🛑 Stopping container $id"
                docker stop $id
            done
        fi
    fi
}

########################################
# Echo function that includes script name on each line for console log readability
echo_msg () {
		echo "$(basename $0): $*"
}

add_mask_if_codebuild() {
    local sensitive_value="$1"

    # Exit early if the sensitive value is empty.
    if [ -z "$sensitive_value" ]; then
        return 0
    fi

    # Only add the mask for the sensitive value in codebuild environment.
    # every line masked or the rest of the key ends up in the log.
    if [ "${TARGET_ENV}" == "codebuild" ]; then
        while IFS= read -r line; do
            if [ -n "$line" ]; then
                echo "::add-mask::$line"
            fi
        done <<< "$sensitive_value"
    fi
}


