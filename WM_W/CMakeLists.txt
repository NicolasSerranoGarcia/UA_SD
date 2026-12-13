cmake_minimum_required(VERSION 3.21)

project(weather_control_office LANGUAGES CXX)

include(CmakeOptions.txt)
include(cmake/boost.cmake)
find_package(CURL 7.85 REQUIRED)
find_package(OpenSSL 1.1.1 REQUIRED COMPONENTS Crypto)
find_package(SQLite3 REQUIRED)
find_package(Threads REQUIRED)

add_subdirectory(src)

add_executable(WM_W src/WM_W.cpp)
target_link_libraries(WM_W PRIVATE wm_weather)

if(BUILD_TESTING)
  include(cmake/test.cmake)
endif()
