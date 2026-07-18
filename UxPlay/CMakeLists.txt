cmake_minimum_required( VERSION 3.13 )

project( uxplay )

message( STATUS "Project name: " ${PROJECT_NAME} )

include(GNUInstallDirs)

set ( CMAKE_CXX_STANDARD 11 )

# IMFW: build as uxplay_receiver (Bonjour + IPC). Override with -DIMFW_RECEIVER=OFF
if ( NOT DEFINED IMFW_RECEIVER )
  if ( WIN32 )
    set( IMFW_RECEIVER ON )
  else()
    set( IMFW_RECEIVER OFF )
  endif()
endif()

if ( IMFW_RECEIVER )
  message( STATUS "******** IMFW receiver build: uxplay_receiver (IPC + Bonjour)" )
  add_definitions( -DIMFW_RECEIVER )
  # Prefer Apple Bonjour / dns_sd on Windows for IMFW
  if ( WIN32 AND NOT DEFINED USE_DNS_SD )
    set( USE_DNS_SD ON CACHE BOOL "Use Bonjour dns_sd for service discovery" )
  endif()
endif()

if (ZOOMFIX )
  message (STATUS "cmake option ZOOMFIX is no longer used (if needed, ZOOMFIX is automatically applied if X11 libraries are present)" )
endif()

if ( ( UNIX AND NOT APPLE ) OR USE_X11 )
  if ( NOT NO_X11_DEPS )
  find_package( X11  )
    if ( X11_FOUND )
      message (STATUS "Will compile using X11 Libraries  (use cmake option -DNO_X11_DEPS=ON if X11 dependence is not wanted)" )
      link_libraries( ${X11_LIBRARIES} )
      include_directories( ${X11_INCLUDE_DIR} )
    else ()
      message (STATUS "X11 libraries not found, will compile without X11 dependence" )
    endif ()
  else()
    message (STATUS "will compile without X11 dependence" )
  endif()
endif()

if( UNIX AND NOT APPLE )
  find_package(PkgConfig REQUIRED)
  pkg_check_modules(DBUS dbus-1>=1.4.12)
  if (DBUS_FOUND )
      add_definitions(-DDBUS )
      include_directories(${DBUS_INCLUDE_DIRS})
      #FreeBSD has this Library in /usr/local/lib
      find_library (DBUS_LIBRARY NAMES dbus-1 PATHS /usr/local/lib)
      if (NOT DBUS_LIBRARY)
      	 message(FATAL_ERROR "libdbus-1 not found")
      endif()
  endif()
endif()

if( UNIX AND NOT APPLE )
  # convert AirPlay colormap 1:3:7:1 to sRGB (1:1:7:1), needed on Linux and BSD
  add_definitions( -DFULL_RANGE_RGB_FIX )
else()
  set( CMAKE_INSTALL_RPATH_USE_LINK_PATH TRUE )
endif()

if (USE_DNS_SD OR ( APPLE AND NOT USE_MDNS ))
  message ( STATUS "******** using Bounjour/Apple dns_sd.h for Service Discovery")
  add_subdirectory( lib/dns_sd)
  if (UNIX AND NOT APPLE)
    add_definitions( -DSUPPRESS_AVAHI_COMPAT_WARNING )
  endif()	     
  if ( APPLE )	
       message ( STATUS "******** use \"cmake -DUSE_MDNS=1\" to build using UxPlay mdnsd code instead of Apple Bonjour" )	
  endif()
else() 
  message ( STATUS "******** using internal minimal mDNSResponder implementation (lib/mdnsd) for Service Discovery")
  if (NOT APPLE)
     message ( STATUS "******** use \"cmake -DUSE_DNS_SD=1\" to build with the previously-used Apple/Avahi dns-sd.h code")
  endif()
  add_subdirectory( lib/mdnsd)
endif()

add_subdirectory( lib/llhttp )
add_subdirectory( lib/playfair )
add_subdirectory( lib )
add_subdirectory( renderers )
add_subdirectory( ipc )

if  ( GST_MACOS )
     add_definitions( -DGST_MACOS )
     message ( STATUS "define GST_MACOS" )
endif()

if ( IMFW_RECEIVER )
  set( UXPLAY_TARGET uxplay_receiver )
else()
  set( UXPLAY_TARGET uxplay )
endif()

add_executable( ${UXPLAY_TARGET} uxplay.cpp )
target_include_directories( ${UXPLAY_TARGET} PRIVATE ${CMAKE_CURRENT_SOURCE_DIR} )
target_link_libraries( ${UXPLAY_TARGET} renderers airplay uxplay_ipc )
if (DBUS_FOUND)
      target_link_libraries( ${UXPLAY_TARGET} ${DBUS_LIBRARY})
endif()

install( TARGETS  ${UXPLAY_TARGET} RUNTIME DESTINATION bin )

# uninstall target
if(NOT TARGET uninstall)
  configure_file(
    "${CMAKE_CURRENT_SOURCE_DIR}/cmake_uninstall.cmake.in"
    "${CMAKE_CURRENT_BINARY_DIR}/cmake_uninstall.cmake"
    IMMEDIATE @ONLY)

  add_custom_target(uninstall
    COMMAND ${CMAKE_COMMAND} -P ${CMAKE_CURRENT_BINARY_DIR}/cmake_uninstall.cmake)
endif()
