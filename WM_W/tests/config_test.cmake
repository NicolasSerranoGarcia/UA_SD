set(test_key "example-key-for-local-config-test")
set(environment
  --unset=OPENWEATHER_API_KEY
  --unset=CENTRAL_API_URL
  --unset=PORT
  --unset=WM_W_PORT
  --unset=WM_W_DB_PATH)
set(central "https://central.example.test")
set(arguments --check-config)
set(expected_port 8080)
set(expected_cities 0)
set(database_dir "${CMAKE_CURRENT_BINARY_DIR}/wm-w-${CASE}")
file(MAKE_DIRECTORY "${database_dir}")
file(REMOVE "${database_dir}/stations.db")
set(database "${database_dir}/stations.db")

if(CASE STREQUAL "missing_key")
  set(expected "Set OPENWEATHER_API_KEY")
elseif(NOT CASE STREQUAL "help")
  list(APPEND environment "OPENWEATHER_API_KEY=${test_key}")
endif()

if(CASE STREQUAL "missing_central")
  set(expected "Set CENTRAL_API_URL")
else()
  if(CASE STREQUAL "invalid_central" OR CASE STREQUAL "cli_overrides")
    set(central "https:///missing-host")
    set(expected "CENTRAL_API_URL must be")
  elseif(CASE STREQUAL "invalid_central_port")
    set(central "https://central.example.test:65536")
    set(expected "CENTRAL_API_URL must be")
  endif()
  list(APPEND environment "CENTRAL_API_URL=${central}")
endif()

if(CASE STREQUAL "environment_port")
  list(APPEND environment "WM_W_PORT=9090" "PORT=9092")
  set(expected_port 9090)
elseif(CASE STREQUAL "railway_port")
  list(APPEND environment "PORT=9092")
  set(expected_port 9092)
elseif(CASE STREQUAL "cli_overrides")
  list(APPEND environment "WM_W_PORT=not-a-number")
  list(APPEND arguments --central-api-url "https://central.example.test"
       --port 9091 --database "${database}")
  set(database ":memory:")
  set(expected_port 9091)
elseif(CASE STREQUAL "help")
  set(arguments --help)
elseif(CASE STREQUAL "invalid_port")
  list(APPEND environment "WM_W_PORT=65536")
  set(expected "WM_W_PORT must be")
elseif(CASE STREQUAL "legacy_import")
  set(contents [[{"cities":{"alicante":{"latitude":38.3,"longitude":-0.4}},"stations":{"1":"alicante"}}]])
  set(expected_cities 1)
elseif(CASE STREQUAL "malformed_json")
  set(contents [[{"cities":{]])
  set(expected "valid JSON")
elseif(CASE STREQUAL "unknown_city")
  set(contents [[{"cities":{"alicante":{"latitude":38.3,"longitude":-0.4}},"stations":{"1":"missing"}}]])
  set(expected "unknown city")
elseif(CASE STREQUAL "invalid_coordinates")
  set(contents [[{"cities":{"alicante":{"latitude":91,"longitude":-0.4}},"stations":{"1":"alicante"}}]])
  set(expected "latitude")
endif()

if(DEFINED contents)
  file(WRITE "${database_dir}/cities.json" "${contents}")
endif()
list(APPEND environment "WM_W_DB_PATH=${database}")

execute_process(
  COMMAND "${CMAKE_COMMAND}" -E env ${environment} "${EXECUTABLE}" ${arguments}
  RESULT_VARIABLE result
  OUTPUT_VARIABLE output
  ERROR_VARIABLE error)

if("${output}${error}" MATCHES "${test_key}")
  message(FATAL_ERROR "WM_W printed the API key")
endif()

if(CASE STREQUAL "help")
  if(NOT result STREQUAL "0" OR NOT output MATCHES "--database" OR NOT output MATCHES "--central-api-url")
    message(FATAL_ERROR "Expected help without credentials (exit: ${result}): ${output}${error}")
  endif()
elseif(CASE STREQUAL "valid" OR CASE STREQUAL "environment_port" OR CASE STREQUAL "railway_port" OR
       CASE STREQUAL "cli_overrides" OR CASE STREQUAL "legacy_import")
  if(NOT result STREQUAL "0" OR NOT output MATCHES "configuration is valid.*${expected_port}.*Tracked cities: ${expected_cities}")
    message(FATAL_ERROR "Expected a valid configuration on port ${expected_port} (exit: ${result}): ${output}${error}")
  endif()
elseif(result STREQUAL "0" OR NOT error MATCHES "${expected}")
  message(FATAL_ERROR "Expected '${expected}' (exit: ${result}): ${output}${error}")
endif()
