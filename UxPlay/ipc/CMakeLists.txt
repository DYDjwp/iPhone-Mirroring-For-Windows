add_library(uxplay_ipc STATIC uxplay_ipc.c)
target_include_directories(uxplay_ipc PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})

if (WIN32)
  # Windows system libraries required by the IPC implementation and by a host
  # that builds pipe security attributes (advapi32: SID/DACL) and randomized
  # pipe names (ole32: CoCreateGuid).
  target_link_libraries(uxplay_ipc PUBLIC kernel32 advapi32 ole32)
endif()
