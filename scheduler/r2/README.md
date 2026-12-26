# R2 后端源码快照

原 resourcectl 和 request_snapshot.py 字节未改，运行依赖 Linux、fcntl 和原机配置。V5 命令行只接入 sched status。原始程序自行调用可能切换全局调度器，请勿直接运行 switch。Linux 在此目录执行 python3 -EsB -m unittest -v test_mock check_rejections check_admission 进行后端 Mock 测试。原始真机证据留在独立实验档案。
