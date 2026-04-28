Running PostgreCache from scratch on a new machine                                                      
                                                     
  Prerequisites
                                                                                                          
  # Debian/Ubuntu
  sudo apt install -y git python3 python3-pip build-essential libreadline-dev zlib1g-dev flex bison       
                                                                                                          
  # Arch/Manjaro                                                                                          
  sudo pacman -S git python python-pip base-devel readline zlib flex bison                                
                                                                                                          
  # Fedora/RHEL                                                                                           
  sudo dnf install -y git python3 python3-pip gcc make readline-devel zlib-devel flex bison
                                                                                                          
  Step 1 — Copy the project files                           
                                                                                                          
  On the source machine, from ~/PostgreCache:                                                             
  scp proxy.py protocol.py router.py session.py registry.py stats.py connection.py \
      run_all.sh setup_postgrecache.sh teardown_postgrecache.sh test_proxy.py \                           
      user@target-machine:~/PostgreCache/                                                                 
                                                                                                          
  Or zip it:                                                                                              
  zip PostgreCache.zip proxy.py protocol.py router.py session.py registry.py \                            
      stats.py connection.py run_all.sh setup_postgrecache.sh teardown_postgrecache.sh test_proxy.py      
                                                                                                          
  Step 2 — On the new machine
                                                                                                          
  mkdir -p ~/PostgreCache && cd ~/PostgreCache              
  # copy/unzip files here, then:                                                                          
                                                                                                          
  chmod +x run_all.sh setup_postgrecache.sh teardown_postgrecache.sh                                      
                                                                                                          
  Step 3 — Start everything                                                                               
                                                            
  bash run_all.sh

  This single command:                                                                                    
  1. Clones PostgreSQL source (~30MB shallow clone) and compiles it — takes 5–10 min the first time
  2. Initialises Master (port 5434) and Cache (port 5435)                                                 
  3. Sets up logical replication between them               
  4. Seeds testdb with users and orders                                                                   
  5. Starts the proxy on port 5433                                                                        
                                                                                                          
  Step 4 — Run tests (separate terminal)                                                                  
                                                                                                          
  cd ~/PostgreCache                                         
  python test_proxy.py --setup                                                                            
   
  --setup will auto-run setup_postgrecache.sh if the master isn't reachable yet.                          
                                                            
  ---                                                                                                     
  After a reboot                                            
                                                                                                          
  The PostgreSQL instances don't start automatically. To bring everything back up:
                                                                                                          
  # Start both DB instances                                 
  ~/postgrecache/master/bin/pg_ctl -D ~/postgrecache/master/data -l /tmp/master.log start                 
  ~/postgrecache/cache/bin/pg_ctl  -D ~/postgrecache/cache/data  -l /tmp/cache.log  start                 
                                                                                                          
  # Then start the proxy                                                                                  
  cd ~/PostgreCache                                                                                       
  python proxy.py --port 5433 --master-port 5434 --cache-port 5435 --dbname testdb --user "$USER"         
                                                            
  Or just re-run bash run_all.sh — it's fully idempotent and skips anything already done.                 
   
  ---                                                                                                     
  Connect manually to verify                                

  # Through the proxy (what your app sees)
  psql -h localhost -p 5433 -d testdb                                                                     
   
  # Direct master                                                                                         
  psql -h localhost -p 5434 -d testdb                       
                                                                                                          
  # Direct cache                                            
  psql -h localhost -p 5435 -d testdb

  # Check routing stats
  psql -h localhost -p 5433 -d testdb -c "SELECT * FROM postgrecache_stats"
